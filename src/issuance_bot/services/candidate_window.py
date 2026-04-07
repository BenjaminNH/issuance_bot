from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from issuance_bot.domain.enums import OcrStatus
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, MediaAsset, OcrResult
from issuance_bot.infra.db.repositories import IntentRepository
from issuance_bot.services.product_line_rules import (
    DEFAULT_DOCUMENT_SIGNALS,
    DEFAULT_ISSUANCE_KEYWORDS,
    DEFAULT_PAYMENT_KEYWORDS,
)


@dataclass(slots=True)
class CandidateWindow:
    session_id: str
    events: list[InboundEvent]
    ocr_results_by_event: dict[str, list[OcrResult]]
    media_assets_by_event: dict[str, list[MediaAsset]]
    open_cases: list[IssuanceCase]
    open_case: IssuanceCase | None
    open_case_count: int
    has_multiple_open_cases: bool
    text_fragments: list[str]
    recognized_doc_types: list[str]
    has_keyword_signal: bool
    has_document_signal: bool
    has_material_signal: bool
    has_payment_signal: bool
    has_open_case: bool
    has_pending_ocr_media: bool
    should_defer_until_ocr: bool
    should_use_llm: bool
    trigger_reasons: list[str]

    @property
    def ocr_results(self) -> list[OcrResult]:
        collected: list[OcrResult] = []
        for results in self.ocr_results_by_event.values():
            collected.extend(results)
        return collected

    @property
    def prompt_excerpt(self) -> str | None:
        merged = "\n".join(fragment.strip() for fragment in self.text_fragments if fragment and fragment.strip())
        return merged[:800] or None


class CandidateWindowBuilder:
    def __init__(
        self,
        db_session: Any,
        *,
        keyword_signals: tuple[str, ...] = DEFAULT_ISSUANCE_KEYWORDS,
        document_signals: frozenset[str] = DEFAULT_DOCUMENT_SIGNALS,
        payment_signals: tuple[str, ...] = DEFAULT_PAYMENT_KEYWORDS,
    ) -> None:
        self.repository = IntentRepository(db_session)
        self.keyword_signals = keyword_signals
        self.document_signals = document_signals
        self.payment_signals = payment_signals

    def build_for_session(self, *, session_id: str, window_size: int) -> CandidateWindow | None:
        events = self.repository.list_pending_events_for_session(session_id=session_id, limit=window_size)
        if not events:
            return None

        event_ids = [event.id for event in events]
        ocr_results_by_event = self.repository.list_ocr_results_for_event_ids(event_ids)
        media_assets_by_event = self.repository.list_media_assets_for_event_ids(event_ids)
        open_cases = self.repository.list_open_cases_for_session(session_id=session_id)
        open_case = open_cases[0] if open_cases else None
        text_fragments = self._collect_texts(events)
        recognized_doc_types = self._collect_doc_types(ocr_results_by_event)

        merged_text = "\n".join(text_fragments)
        has_keyword_signal = any(keyword in merged_text for keyword in self.keyword_signals)
        has_document_signal = any(doc_type in self.document_signals for doc_type in recognized_doc_types)
        has_payment_signal = any(keyword in merged_text for keyword in self.payment_signals)
        has_material_signal = any(event.message_type.value in {"image", "file"} for event in events)
        has_open_case = open_case is not None
        open_case_count = len(open_cases)
        has_multiple_open_cases = open_case_count > 1
        has_pending_ocr_media = self._has_pending_ocr_media(media_assets_by_event=media_assets_by_event)
        should_defer_until_ocr = has_material_signal and not has_keyword_signal and not has_document_signal and has_pending_ocr_media

        trigger_reasons: list[str] = []
        if has_keyword_signal:
            trigger_reasons.append("keyword_signal")
        if has_document_signal:
            trigger_reasons.append("document_signal")
        if has_material_signal:
            trigger_reasons.append("material_signal")
        if has_payment_signal:
            trigger_reasons.append("payment_signal")
        if has_open_case:
            trigger_reasons.append("open_case")
        if has_multiple_open_cases:
            trigger_reasons.append("multiple_open_cases")
        if should_defer_until_ocr:
            trigger_reasons.append("awaiting_ocr")

        return CandidateWindow(
            session_id=session_id,
            events=events,
            ocr_results_by_event=ocr_results_by_event,
            media_assets_by_event=media_assets_by_event,
            open_cases=open_cases,
            open_case=open_case,
            open_case_count=open_case_count,
            has_multiple_open_cases=has_multiple_open_cases,
            text_fragments=text_fragments,
            recognized_doc_types=recognized_doc_types,
            has_keyword_signal=has_keyword_signal,
            has_document_signal=has_document_signal,
            has_material_signal=has_material_signal,
            has_payment_signal=has_payment_signal,
            has_open_case=has_open_case,
            has_pending_ocr_media=has_pending_ocr_media,
            should_defer_until_ocr=should_defer_until_ocr,
            should_use_llm=has_keyword_signal or has_document_signal or has_payment_signal or has_open_case,
            trigger_reasons=trigger_reasons,
        )

    @staticmethod
    def _collect_texts(events: list[InboundEvent]) -> list[str]:
        texts: list[str] = []
        for event in events:
            if event.text_preview:
                texts.append(event.text_preview.strip())
            raw_payload = event.raw_payload or {}
            raw_title = str(raw_payload.get("title") or "").strip()
            if raw_title and raw_title not in texts:
                texts.append(raw_title)
        return [text for text in texts if text]

    @staticmethod
    def _collect_doc_types(ocr_results_by_event: dict[str, list[OcrResult]]) -> list[str]:
        doc_types: list[str] = []
        for results in ocr_results_by_event.values():
            for result in results:
                doc_type = str(result.doc_type or "").strip().lower()
                if doc_type and doc_type not in doc_types:
                    doc_types.append(doc_type)
        return doc_types

    @staticmethod
    def _has_pending_ocr_media(*, media_assets_by_event: dict[str, list[MediaAsset]]) -> bool:
        for media_assets in media_assets_by_event.values():
            for media_asset in media_assets:
                if media_asset.ocr_status in {OcrStatus.PENDING, OcrStatus.PROCESSING}:
                    return True
        return False
