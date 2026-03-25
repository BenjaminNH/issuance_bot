from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from issuance_bot.adapters.llm.openrouter import OpenRouterError
from issuance_bot.domain.enums import IntentType
from issuance_bot.services.candidate_window import CandidateWindow


class ChatCompletionProtocol(Protocol):
    provider_name: str

    def chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str: ...


@dataclass(slots=True)
class IntentLlmEvaluation:
    intent: IntentType
    confidence: float
    trigger_reason: str
    customer_display_name: str | None = None


class IntentLlmEvaluator:
    def __init__(self, chat_adapter: ChatCompletionProtocol) -> None:
        self.chat_adapter = chat_adapter

    def evaluate(self, window: CandidateWindow) -> IntentLlmEvaluation:
        content = self.chat_adapter.chat_completion(
            messages=[
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": self._user_prompt(window)},
            ],
            temperature=0.1,
            max_tokens=700,
        )
        payload = self._extract_json_object(content)
        intent = self._coerce_intent(payload.get("intent"))
        confidence = self._coerce_confidence(payload.get("confidence"))
        trigger_reason = str(payload.get("trigger_reason") or "llm_candidate_evaluation")
        customer_display_name = payload.get("customer_display_name")
        if not isinstance(customer_display_name, str) or not customer_display_name.strip():
            customer_display_name = None
        return IntentLlmEvaluation(
            intent=intent,
            confidence=confidence,
            trigger_reason=trigger_reason,
            customer_display_name=customer_display_name,
        )

    @staticmethod
    def _system_prompt() -> str:
        return (
            "你是保险出单群聊的意图识别器。"
            "请严格根据输入上下文判断当前窗口属于哪种意图，"
            "只输出 JSON 对象，不要输出额外解释。"
            'intent 只能是: "new_issuance_request", "supplementary_material", '
            '"payment_related", "status_inquiry", "casual_chat", "unknown"。'
            "confidence 必须是 0 到 1 之间的小数。"
            "判断规则：如果 open_case=false 且出现身份证/行驶证/驾驶证等有效证照材料，优先判断为 new_issuance_request；"
            "只有 open_case=true 或明确是补发/补充/追加资料时，才优先判断 supplementary_material。"
        )

    def _user_prompt(self, window: CandidateWindow) -> str:
        event_summaries = [
            {
                "message_type": event.message_type.value,
                "text_preview": event.text_preview,
                "raw_title": (event.raw_payload or {}).get("title"),
            }
            for event in window.events
        ]
        ocr_summaries = []
        for event_id, results in window.ocr_results_by_event.items():
            for result in results:
                ocr_summaries.append(
                    {
                        "event_id": event_id,
                        "doc_type": result.doc_type,
                        "fields": result.fields_json,
                    }
                )
        payload = {
            "session_id": window.session_id,
            "open_case": window.has_open_case,
            "trigger_reasons": window.trigger_reasons,
            "recognized_doc_types": window.recognized_doc_types,
            "messages": event_summaries,
            "ocr_results": ocr_summaries,
            "instructions": {
                "domain_hint": "这是专门的保险出单群，OCR 有效证照与业务关键词是并列信号，不要求先出现关键词。",
                "decision_rules": [
                    "open_case=false 且有有效证照材料时，默认优先判断 new_issuance_request",
                    "open_case=true 时，新进材料更可能是 supplementary_material",
                    "不要把单纯存在证照材料误判成 supplementary_material，除非已存在 open_case 或明显是补资料",
                ],
                "output_schema": {
                    "intent": "enum",
                    "confidence": "float",
                    "trigger_reason": "string",
                    "customer_display_name": "string|null",
                },
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _extract_json_object(content: str) -> dict[str, Any]:
        stripped = content.strip()
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            start = stripped.find("{")
            end = stripped.rfind("}")
            if start == -1 or end == -1 or end <= start:
                raise OpenRouterError(f"LLM response is not valid JSON: {content!r}") from None
            payload = json.loads(stripped[start : end + 1])
        if not isinstance(payload, dict):
            raise OpenRouterError(f"LLM response JSON is not an object: {payload!r}")
        return payload

    @staticmethod
    def _coerce_intent(value: object) -> IntentType:
        try:
            return IntentType(str(value))
        except ValueError:
            raise OpenRouterError(f"LLM returned unsupported intent: {value!r}") from None

    @staticmethod
    def _coerce_confidence(value: object) -> float:
        try:
            confidence = float(value)
        except (TypeError, ValueError):
            return 0.5
        return max(0.0, min(1.0, confidence))
