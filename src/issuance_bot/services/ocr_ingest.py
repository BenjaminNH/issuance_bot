from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from issuance_bot.domain.enums import OcrStatus
from issuance_bot.infra.db.models import MediaAsset
from issuance_bot.infra.db.repositories import OcrRepository
from issuance_bot.services.ocr_cascade import OcrCascade


class OcrProviderProtocol(Protocol):
    provider_name: str

    def classify_or_detect(self, file_path: Path) -> dict[str, Any]: ...


@dataclass(slots=True)
class OcrIngestSummary:
    status: str
    media_id: str
    doc_type: str | None = None
    raw_result_path: str | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class OcrIngestService:
    db_session: Any
    provider: OcrProviderProtocol
    raw_result_dir: Path
    vehicle_certificate_provider: OcrProviderProtocol | None = None
    repository: OcrRepository = field(init=False)

    def __post_init__(self) -> None:
        self.repository = OcrRepository(self.db_session)
        self.raw_result_dir.mkdir(parents=True, exist_ok=True)
        if self.vehicle_certificate_provider is not None and not isinstance(self.provider, OcrCascade):
            self.provider = OcrCascade(
                primary_provider=self.provider,
                vehicle_certificate_provider=self.vehicle_certificate_provider,
            )

    def process_media_asset(self, media_asset: MediaAsset) -> OcrIngestSummary:
        existing_result = self.repository.find_ocr_result_by_media_id(media_asset.id)
        if existing_result is not None:
            return OcrIngestSummary(
                status="skipped",
                media_id=media_asset.id,
                doc_type=existing_result.doc_type,
                raw_result_path=existing_result.raw_result_path,
            )

        file_path = Path(media_asset.file_path).resolve()
        if not file_path.exists():
            self.repository.mark_media_status(media_asset, status=OcrStatus.FAILED)
            self.db_session.commit()
            return OcrIngestSummary(status="failed", media_id=media_asset.id)

        self.repository.mark_media_status(media_asset, status=OcrStatus.PROCESSING)
        self.db_session.commit()

        try:
            provider_result = self.provider.classify_or_detect(file_path)
            raw_result_path = self.raw_result_dir / f"{media_asset.id}.json"
            raw_result_path.write_text(
                json.dumps(provider_result.get("raw_response", {}), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            doc_type = str(provider_result.get("doc_type") or "") or None
            self.repository.create_ocr_result(
                result_id=self._stable_result_id(media_asset.id, provider_result.get("provider", self.provider.provider_name)),
                media_id=media_asset.id,
                provider=str(provider_result.get("provider") or self.provider.provider_name),
                doc_type=doc_type,
                confidence=provider_result.get("confidence"),
                fields_json=provider_result.get("fields_json"),
                raw_result_path=str(raw_result_path),
            )
            self.repository.mark_media_status(
                media_asset,
                status=OcrStatus.COMPLETED,
                doc_type=doc_type,
            )
            self.db_session.commit()
            return OcrIngestSummary(
                status="processed",
                media_id=media_asset.id,
                doc_type=doc_type,
                raw_result_path=str(raw_result_path),
            )
        except Exception:
            self.repository.mark_media_status(media_asset, status=OcrStatus.FAILED)
            self.db_session.commit()
            return OcrIngestSummary(status="failed", media_id=media_asset.id)

    def _stable_result_id(self, media_id: str, provider: object) -> str:
        encoded = f"{media_id}|{provider}".encode("utf-8")
        return f"ocr_{hashlib.sha1(encoded).hexdigest()[:24]}"
