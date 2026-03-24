from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import httpx


class TencentCloudOcrError(RuntimeError):
    """Raised when Tencent Cloud OCR returns a user-actionable failure."""


def _sign(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _strip_request_id(response_payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in response_payload.items() if key != "RequestId"}


@dataclass(slots=True)
class TencentCloudOcrAdapter:
    secret_id: str
    secret_key: str
    region: str = "ap-guangzhou"
    endpoint: str = "ocr.tencentcloudapi.com"
    version: str = "2018-11-19"
    http_client: httpx.Client | None = None
    clock: Callable[[], int] | None = None

    provider_name = "tencent_ocr"

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=30.0)
        if self.clock is None:
            self.clock = lambda: int(time.time())

    def _authorization(self, *, action: str, payload_json: str, timestamp: int) -> str:
        date = datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d")
        canonical_headers = f"content-type:application/json; charset=utf-8\nhost:{self.endpoint}\n"
        signed_headers = "content-type;host"
        canonical_request = (
            "POST\n/\n\n"
            f"{canonical_headers}\n"
            f"{signed_headers}\n"
            f"{_sha256_hex(payload_json)}"
        )
        credential_scope = f"{date}/ocr/tc3_request"
        string_to_sign = (
            "TC3-HMAC-SHA256\n"
            f"{timestamp}\n"
            f"{credential_scope}\n"
            f"{_sha256_hex(canonical_request)}"
        )
        secret_date = _sign(f"TC3{self.secret_key}".encode("utf-8"), date)
        secret_service = _sign(secret_date, "ocr")
        secret_signing = _sign(secret_service, "tc3_request")
        signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return (
            "TC3-HMAC-SHA256 "
            f"Credential={self.secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

    def _request(self, *, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        timestamp = self.clock()
        headers = {
            "Authorization": self._authorization(action=action, payload_json=payload_json, timestamp=timestamp),
            "Content-Type": "application/json; charset=utf-8",
            "Host": self.endpoint,
            "X-TC-Action": action,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": self.version,
            "X-TC-Region": self.region,
        }
        response = self.http_client.post(
            f"https://{self.endpoint}/",
            headers=headers,
            content=payload_json.encode("utf-8"),
        )
        try:
            payload_data = response.json()
        except ValueError:
            payload_data = {"raw_text": response.text}
        if not response.is_success:
            raise TencentCloudOcrError(
                f"Tencent Cloud OCR request failed with {response.status_code}: {payload_data!r}"
            )
        if isinstance(payload_data.get("Response"), dict) and payload_data["Response"].get("Error"):
            raise TencentCloudOcrError(
                f"Tencent Cloud OCR returned an API error: {payload_data['Response']['Error']!r}"
            )
        return payload_data

    def _image_base64(self, file_path: Path) -> str:
        return base64.b64encode(file_path.read_bytes()).decode("utf-8")

    def classify_or_detect(self, file_path: str | Path) -> dict[str, Any]:
        resolved_path = Path(file_path).resolve()
        payload = {
            "ImageBase64": self._image_base64(resolved_path),
            "DiscernType": [
                "IDCardFront",
                "IDCardBack",
                "DriverLicenseFront",
                "DriverLicenseBack",
                "VehicleLicenseFront",
                "VehicleLicenseBack",
            ],
        }
        classify_response = self._request(action="ClassifyDetectOCR", payload=payload)
        classify_info = ((classify_response.get("Response") or {}).get("ClassifyDetectInfos") or [{}])[0]
        classify_type = str(classify_info.get("Type") or "")

        if classify_type.startswith("IDCard"):
            detect_action = ("id_card", "IDCardOCR", {})
        elif classify_type.startswith("DriverLicense"):
            detect_action = ("driver_license", "DriverLicenseOCR", {"CardSide": "DOUBLE"})
        elif classify_type.startswith("VehicleLicense"):
            detect_action = ("vehicle_license", "VehicleLicenseOCR", {"CardSide": "DOUBLE"})
        else:
            detect_action = None

        if detect_action is None:
            return {
                "provider": self.provider_name,
                "doc_type": "other",
                "confidence": None,
                "fields_json": {},
                "raw_response": {"classify": classify_response, "detect": None},
            }

        doc_type, action, extra_payload = detect_action
        detect_response = self._request(
            action=action,
            payload={"ImageBase64": payload["ImageBase64"], **extra_payload},
        )
        response_body = detect_response.get("Response") or {}
        return {
            "provider": self.provider_name,
            "doc_type": doc_type,
            "confidence": None,
            "fields_json": _strip_request_id(response_body),
            "raw_response": {"classify": classify_response, "detect": detect_response},
        }
