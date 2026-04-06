from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx


class BaiduVehicleCertificateOcrError(RuntimeError):
    """Raised when Baidu OCR vehicle-certificate API returns an actionable failure."""


def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value).strip()
    if isinstance(value, dict):
        words = value.get("words")
        if isinstance(words, str):
            return words.strip()
    return ""


def _lookup_value(payload: dict[str, Any], *keys: str) -> str:
    containers: list[dict[str, Any]] = [payload]
    words_result = payload.get("words_result")
    if isinstance(words_result, dict):
        containers.append(words_result)

    for container in containers:
        for key in keys:
            if key in container:
                extracted = _extract_text(container[key])
                if extracted:
                    return extracted
    return ""


def _normalize_vehicle_certificate_fields(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = {
        "vehicle_model": _lookup_value(payload, "CarModel", "VehicleModel", "车辆型号"),
        "vin": _lookup_value(payload, "VinNo", "VIN", "车辆识别代号", "车辆识别代号(VIN)"),
        "engine_number": _lookup_value(payload, "EngineNo", "发动机号"),
        "fuel_type_display": _lookup_value(payload, "FuelType", "燃料种类"),
        "max_design_speed": _lookup_value(payload, "SpeedLimit", "最高设计车速"),
        "curb_weight": _lookup_value(payload, "SaddleMass", "整备质量"),
        "gross_weight": _lookup_value(payload, "TotalWeight", "总质量"),
        "manufacture_date": _lookup_value(payload, "ManufactureDate", "车辆制造日期"),
        "vehicle_brand": _lookup_value(payload, "CarBrand", "车辆品牌"),
    }
    return {key: value for key, value in normalized.items() if str(value).strip()}


def _looks_like_vehicle_certificate(fields: dict[str, Any]) -> bool:
    core_keys = ("vehicle_model", "vin", "engine_number", "vehicle_brand")
    hit_count = sum(1 for key in core_keys if str(fields.get(key) or "").strip())
    return hit_count >= 2


@dataclass(slots=True)
class BaiduVehicleCertificateOcrAdapter:
    api_key: str
    secret_key: str
    oauth_endpoint: str = "https://aip.baidubce.com/oauth/2.0/token"
    ocr_endpoint: str = "https://aip.baidubce.com/rest/2.0/ocr/v1/vehicle_certificate"
    http_client: httpx.Client | None = None
    token_fetcher: Callable[[], str] | None = None

    provider_name = "baidu_ocr"

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=30.0)
        if self.token_fetcher is None:
            self.token_fetcher = self._fetch_access_token

    def _fetch_access_token(self) -> str:
        response = self.http_client.post(
            self.oauth_endpoint,
            data={
                "grant_type": "client_credentials",
                "client_id": self.api_key,
                "client_secret": self.secret_key,
            },
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {"raw_text": response.text}
        if not response.is_success:
            raise BaiduVehicleCertificateOcrError(
                f"Baidu OAuth request failed with {response.status_code}: {payload!r}"
            )
        if isinstance(payload, dict) and payload.get("error"):
            raise BaiduVehicleCertificateOcrError(f"Baidu OAuth returned API error: {payload!r}")
        token = str((payload or {}).get("access_token") or "").strip()
        if not token:
            raise BaiduVehicleCertificateOcrError("Baidu OAuth did not return access_token.")
        return token

    @staticmethod
    def _image_base64(file_path: Path) -> str:
        return base64.b64encode(file_path.read_bytes()).decode("utf-8")

    def classify_or_detect(self, file_path: str | Path) -> dict[str, Any]:
        resolved_path = Path(file_path).resolve()
        access_token = self.token_fetcher()
        response = self.http_client.post(
            self.ocr_endpoint,
            params={"access_token": access_token},
            data={"image": self._image_base64(resolved_path)},
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {"raw_text": response.text}
        if not response.is_success:
            raise BaiduVehicleCertificateOcrError(
                f"Baidu vehicle_certificate request failed with {response.status_code}: {payload!r}"
            )
        if isinstance(payload, dict) and payload.get("error_code"):
            raise BaiduVehicleCertificateOcrError(f"Baidu vehicle_certificate API error: {payload!r}")

        normalized_fields = _normalize_vehicle_certificate_fields(payload if isinstance(payload, dict) else {})
        if not _looks_like_vehicle_certificate(normalized_fields):
            return {
                "provider": self.provider_name,
                "doc_type": "other",
                "confidence": None,
                "fields_json": {},
                "raw_response": payload,
            }
        return {
            "provider": self.provider_name,
            "doc_type": "vehicle_certificate",
            "confidence": None,
            "fields_json": normalized_fields,
            "raw_response": payload,
        }

