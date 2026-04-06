from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class OcrCascadeError(RuntimeError):
    """Raised when fallback OCR in cascade fails after unsupported primary classification."""


class OcrProviderProtocol(Protocol):
    provider_name: str

    def classify_or_detect(self, file_path: Path) -> dict[str, Any]: ...


def _doc_type(result: dict[str, Any]) -> str:
    return str(result.get("doc_type") or "").strip().lower()


def _supported_primary_doc(result: dict[str, Any]) -> bool:
    return _doc_type(result) in {"id_card", "vehicle_license", "driver_license"}


@dataclass(slots=True)
class OcrCascade:
    primary_provider: OcrProviderProtocol
    vehicle_certificate_provider: OcrProviderProtocol | None = None

    provider_name = "ocr_cascade"

    def classify_or_detect(self, file_path: str | Path) -> dict[str, Any]:
        resolved_path = Path(file_path).resolve()
        primary_result = self.primary_provider.classify_or_detect(resolved_path)
        if _supported_primary_doc(primary_result):
            return primary_result

        if self.vehicle_certificate_provider is None:
            return primary_result

        try:
            fallback_result = self.vehicle_certificate_provider.classify_or_detect(resolved_path)
        except Exception as exc:  # pragma: no cover - covered via ingest behavior test
            raise OcrCascadeError("Fallback vehicle-certificate OCR failed.") from exc

        if _doc_type(fallback_result) == "vehicle_certificate":
            return {
                "provider": str(fallback_result.get("provider") or self.vehicle_certificate_provider.provider_name),
                "doc_type": "vehicle_certificate",
                "confidence": fallback_result.get("confidence"),
                "fields_json": dict(fallback_result.get("fields_json") or {}),
                "raw_response": {
                    "cascade": {
                        "strategy": "tencent_classify_then_baidu_vehicle_certificate",
                        "primary": primary_result.get("raw_response"),
                        "fallback": fallback_result.get("raw_response"),
                    }
                },
            }

        return {
            "provider": self.provider_name,
            "doc_type": "other",
            "confidence": None,
            "fields_json": {},
            "raw_response": {
                "cascade": {
                    "strategy": "tencent_classify_then_baidu_vehicle_certificate",
                    "primary": primary_result.get("raw_response"),
                    "fallback": fallback_result.get("raw_response"),
                }
            },
        }

