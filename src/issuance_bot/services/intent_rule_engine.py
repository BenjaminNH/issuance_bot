from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus, IntentType
from issuance_bot.infra.db.models import InboundEvent, OcrResult
from issuance_bot.infra.db.repositories import IntentRepository

ISSUANCE_KEYWORDS = (
    "出单",
    "报价",
    "续保",
    "交强",
    "商业险",
    "车船税",
    "保单",
    "邮箱",
    "身份证",
    "行驶证",
    "驾驶证",
)
SUPPLEMENTARY_KEYWORDS = ("补", "补充", "再发", "追加")
DOC_SIGNALS = {"id_card", "vehicle_license", "driver_license"}


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = hashlib.sha1(encoded).hexdigest()[:24]
    return f"{prefix}_{digest}"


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


def _extract_customer_name(ocr_results: list[OcrResult]) -> str | None:
    for result in ocr_results:
        fields = result.fields_json or {}
        for key in ("Name", "姓名", "name"):
            value = fields.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


@dataclass(slots=True)
class IntentDecision:
    intent: IntentType
    confidence: float
    trigger_reason: str


@dataclass(slots=True)
class IntentRuleEngine:
    db_session: Session
    repository: IntentRepository = field(init=False)

    def __post_init__(self) -> None:
        self.repository = IntentRepository(self.db_session)

    def process_session(self, *, session_id: str, window_size: int) -> dict[str, object]:
        events = self.repository.list_pending_events_for_session(session_id=session_id, limit=window_size)
        if not events:
            return {"status": "noop", "session_id": session_id, "intent": IntentType.UNKNOWN.value}

        event_ids = [event.id for event in events]
        ocr_results_map = self.repository.list_ocr_results_by_event_ids(event_ids=event_ids)
        ocr_results = [result for items in ocr_results_map.values() for result in items]
        open_case = self.repository.find_open_case_for_session(session_id=session_id)

        decision = self._decide_intent(events=events, ocr_results=ocr_results, has_open_case=open_case is not None)
        customer_display_name = _extract_customer_name(ocr_results)
        window_start = events[0].captured_at
        window_end = events[-1].captured_at
        prompt_excerpt = "\n".join(_collect_texts(events))[:800] or None

        case_id: str | None = None
        if decision.intent == IntentType.NEW_ISSUANCE_REQUEST:
            case_payload = {"session_id": session_id, "window_start": window_start.isoformat(), "event_id": event_ids[0]}
            created_case = self.repository.create_issuance_case(
                case_id=_stable_id("case", case_payload),
                session_id=session_id,
                status=CaseStatus.COLLECTING_MATERIALS,
                customer_display_name=customer_display_name,
                intent_confidence=decision.confidence,
            )
            case_id = created_case.id
        elif decision.intent == IntentType.SUPPLEMENTARY_MATERIAL and open_case is not None:
            self.repository.update_case(
                open_case,
                status=CaseStatus.COLLECTING_MATERIALS,
                intent_confidence=decision.confidence,
                customer_display_name=customer_display_name,
            )
            case_id = open_case.id

        run_payload = {
            "session_id": session_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "intent": decision.intent.value,
            "event_ids": event_ids,
        }
        self.repository.create_intent_run(
            run_id=_stable_id("intent", run_payload),
            session_id=session_id,
            case_id=case_id,
            window_start=window_start,
            window_end=window_end,
            trigger_reason=decision.trigger_reason,
            result_intent=decision.intent,
            confidence=decision.confidence,
            prompt_excerpt=prompt_excerpt,
        )
        self.repository.mark_events_processed(event_ids=event_ids)
        self.db_session.commit()
        return {
            "status": "processed",
            "session_id": session_id,
            "intent": decision.intent.value,
            "case_id": case_id,
            "processed_event_count": len(event_ids),
        }

    def _decide_intent(
        self,
        *,
        events: list[InboundEvent],
        ocr_results: list[OcrResult],
        has_open_case: bool,
    ) -> IntentDecision:
        texts = _collect_texts(events)
        merged_text = "\n".join(texts)
        has_issuance_keyword = any(keyword in merged_text for keyword in ISSUANCE_KEYWORDS)
        has_supplementary_keyword = any(keyword in merged_text for keyword in SUPPLEMENTARY_KEYWORDS)
        has_media_message = any(event.message_type.value in {"image", "file"} for event in events)
        has_doc_signal = any((result.doc_type or "").lower() in DOC_SIGNALS for result in ocr_results)

        if has_open_case and (has_media_message or has_doc_signal or has_supplementary_keyword):
            return IntentDecision(
                intent=IntentType.SUPPLEMENTARY_MATERIAL,
                confidence=0.91,
                trigger_reason="rule_engine:open_case_with_material",
            )
        if has_doc_signal or has_issuance_keyword:
            return IntentDecision(
                intent=IntentType.NEW_ISSUANCE_REQUEST,
                confidence=0.88 if has_doc_signal else 0.72,
                trigger_reason="rule_engine:material_or_keyword",
            )
        return IntentDecision(
            intent=IntentType.CASUAL_CHAT,
            confidence=0.8,
            trigger_reason="rule_engine:no_issuance_signal",
        )
