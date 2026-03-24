from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import OcrStatus
from issuance_bot.infra.db.models import MediaAsset, OcrResult


@dataclass(slots=True)
class OcrRepository:
    db_session: Session

    def list_pending_media(self, *, limit: int) -> list[MediaAsset]:
        statement = (
            select(MediaAsset)
            .where(MediaAsset.ocr_status == OcrStatus.PENDING)
            .order_by(MediaAsset.created_at, MediaAsset.id)
            .limit(limit)
        )
        return list(self.db_session.exec(statement))

    def find_ocr_result_by_media_id(self, media_id: str) -> OcrResult | None:
        statement = select(OcrResult).where(OcrResult.media_id == media_id)
        return self.db_session.exec(statement).first()

    def mark_media_status(self, media_asset: MediaAsset, *, status: OcrStatus, doc_type: str | None = None) -> None:
        media_asset.ocr_status = status
        if doc_type is not None:
            media_asset.doc_type = doc_type
        self.db_session.add(media_asset)

    def create_ocr_result(
        self,
        *,
        result_id: str,
        media_id: str,
        provider: str,
        doc_type: str | None,
        confidence: float | None,
        fields_json: dict[str, Any] | None,
        raw_result_path: str | None,
    ) -> OcrResult:
        result = OcrResult(
            id=result_id,
            media_id=media_id,
            provider=provider,
            doc_type=doc_type,
            confidence=confidence,
            fields_json=fields_json,
            raw_result_path=raw_result_path,
        )
        self.db_session.add(result)
        return result
