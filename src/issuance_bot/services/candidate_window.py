from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from issuance_bot.domain.enums import OcrStatus
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, MediaAsset, OcrResult
from issuance_bot.infra.db.repositories import IntentRepository
from issuance_bot.services.product_line_rules import (
    DEFAULT_DOCUMENT_SIGNALS,
    DEFAULT_ISSUANCE_KEYWORDS,
    DEFAULT_PAYMENT_KEYWORDS,
)


BARE_AMOUNT_PATTERN = re.compile(r"^\d{2,4}$")


@dataclass(slots=True)
class CandidateWindow:
    session_id: str
    events: list[InboundEvent]
    recent_processed_events: list[InboundEvent]
    ocr_results_by_event: dict[str, list[OcrResult]]
    media_assets_by_event: dict[str, list[MediaAsset]]
    open_cases: list[IssuanceCase]
    open_case_summaries: list[dict[str, Any]]
    payment_delivery_context: dict[str, Any]
    open_case: IssuanceCase | None
    open_case_count: int
    has_multiple_open_cases: bool
    text_fragments: list[str]
    recent_context_fragments: list[str]
    recognized_doc_types: list[str]
    has_keyword_signal: bool
    has_document_signal: bool
    has_material_signal: bool
    has_amount_signal: bool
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
        recent_processed_limit: int = 6,
    ) -> None:
        self.repository = IntentRepository(db_session)
        self.keyword_signals = keyword_signals
        self.document_signals = document_signals
        self.payment_signals = payment_signals
        self.recent_processed_limit = recent_processed_limit

    def build_for_session(self, *, session_id: str, window_size: int) -> CandidateWindow | None:
        events = self.repository.list_pending_events_for_session(session_id=session_id, limit=window_size)
        if not events:
            return None

        event_ids = [event.id for event in events]
        ocr_results_by_event = self.repository.list_ocr_results_for_event_ids(event_ids)
        media_assets_by_event = self.repository.list_media_assets_for_event_ids(event_ids)
        open_cases = self.repository.list_open_cases_for_session(session_id=session_id)
        recent_processed_events = self.repository.list_recent_processed_events_for_session(
            session_id=session_id,
            before=events[0].captured_at,
            limit=self.recent_processed_limit,
        )
        open_case = open_cases[0] if open_cases else None
        text_fragments = self._collect_texts(events)
        recent_context_fragments = self._collect_texts(recent_processed_events)
        recognized_doc_types = self._collect_doc_types(ocr_results_by_event)
        open_case_summaries = [self._summarize_open_case(issuance_case) for issuance_case in open_cases]

        merged_text = "\n".join(text_fragments)
        has_keyword_signal = any(keyword in merged_text for keyword in self.keyword_signals)
        has_document_signal = any(doc_type in self.document_signals for doc_type in recognized_doc_types)
        has_amount_signal = any(self._looks_like_amount_signal(fragment) for fragment in text_fragments)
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
        if has_amount_signal:
            trigger_reasons.append("amount_signal")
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
            recent_processed_events=recent_processed_events,
            ocr_results_by_event=ocr_results_by_event,
            media_assets_by_event=media_assets_by_event,
            open_cases=open_cases,
            open_case_summaries=open_case_summaries,
            payment_delivery_context=self._build_payment_delivery_context(open_case),
            open_case=open_case,
            open_case_count=open_case_count,
            has_multiple_open_cases=has_multiple_open_cases,
            text_fragments=text_fragments,
            recent_context_fragments=recent_context_fragments,
            recognized_doc_types=recognized_doc_types,
            has_keyword_signal=has_keyword_signal,
            has_document_signal=has_document_signal,
            has_material_signal=has_material_signal,
            has_amount_signal=has_amount_signal,
            has_payment_signal=has_payment_signal,
            has_open_case=has_open_case,
            has_pending_ocr_media=has_pending_ocr_media,
            should_defer_until_ocr=should_defer_until_ocr,
            should_use_llm=has_keyword_signal
            or has_document_signal
            or has_amount_signal
            or has_payment_signal
            or has_open_case,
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

    @staticmethod
    def _summarize_open_case(issuance_case: IssuanceCase) -> dict[str, Any]:
        return {
            "case_id": issuance_case.id,
            "status": issuance_case.status.value if hasattr(issuance_case.status, "value") else str(issuance_case.status),
            "customer_display_name": issuance_case.customer_display_name,
            "accident_insurance_amount": issuance_case.accident_insurance_amount,
            "accident_insurance_amount_source": issuance_case.accident_insurance_amount_source,
            "required_fields_ready": issuance_case.required_fields_ready,
            "received_materials": list(issuance_case.received_materials_json or []),
            "missing_materials": list(issuance_case.missing_materials_json or []),
            "payment_qr_sent_at": (
                issuance_case.payment_qr_sent_at.isoformat() if issuance_case.payment_qr_sent_at is not None else None
            ),
        }

    @staticmethod
    def _build_payment_delivery_context(open_case: IssuanceCase | None) -> dict[str, Any]:
        if open_case is None:
            return {
                "has_open_case": False,
                "payment_status": "unknown",
                "delivery_status": "pending",
                "payment_qr_sent_at": None,
                "next_mail_poll_at": None,
            }
        return {
            "has_open_case": True,
            "payment_status": open_case.payment_status,
            "delivery_status": open_case.delivery_status,
            "payment_qr_sent_at": open_case.payment_qr_sent_at.isoformat() if open_case.payment_qr_sent_at else None,
            "next_mail_poll_at": open_case.next_mail_poll_at.isoformat() if open_case.next_mail_poll_at else None,
        }

    @staticmethod
    def _looks_like_amount_signal(text: str) -> bool:
        normalized = str(text or "").strip()
        if not normalized:
            return False
        if BARE_AMOUNT_PATTERN.fullmatch(normalized):
            return True
        return normalized.startswith("加") or normalized.startswith("出")
