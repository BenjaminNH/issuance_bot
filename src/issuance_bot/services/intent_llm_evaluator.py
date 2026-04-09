from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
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


VALID_WINDOW_ACTIONS = {"process", "wait_more", "split_required", "ambiguous", "manual_review"}
VALID_CONSUME_MODES = {"all_primary_pending", "through_event_id", "event_ids", "none"}
VALID_CASE_BINDING_MODES = {
    "create_new_case",
    "update_existing_case",
    "payment_for_existing_case",
    "status_for_existing_case",
    "ambiguous",
}
VALID_AMOUNT_KINDS = {"accident_addon", "total_quote", "ambiguous", "none"}
VALID_PAYMENT_KINDS = {
    "none",
    "paid_text",
    "payment_screenshot",
    "payment_evidence",
    "payment_query",
    "qr_request",
    "duplicate_payment_status",
}
REQUIRED_TOP_LEVEL_KEYS = (
    "window_action",
    "intent",
    "intent_confidence",
    "trigger_reason",
    "customer_display_name",
    "consume_strategy",
    "case_binding",
    "amount_semantics",
    "payment_signal",
    "party_hints",
    "needs_more_context",
    "episode_count",
    "episodes",
)
REQUIRED_OBJECT_KEYS: dict[str, tuple[str, ...]] = {
    "consume_strategy": ("mode", "through_event_id", "event_ids"),
    "case_binding": ("mode", "target_case_id", "binding_confidence", "reason"),
    "amount_semantics": ("kind", "raw_amount", "raw_text", "amount_confidence", "needs_catalog_resolution"),
    "payment_signal": ("kind", "confidence", "evidence_text"),
    "needs_more_context": ("required", "min_additional_messages", "reason"),
}


class LlmContractError(OpenRouterError):
    """Raised when the LLM omits required structured-response fields."""

    def __init__(
        self,
        *,
        message: str,
        missing_top_level_keys: list[str] | None = None,
        missing_nested_keys: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.missing_top_level_keys = missing_top_level_keys or []
        self.missing_nested_keys = missing_nested_keys or {}


@dataclass(slots=True)
class IntentConsumeStrategy:
    mode: str = "all_primary_pending"
    through_event_id: str | None = None
    event_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CaseBindingHint:
    mode: str = "ambiguous"
    target_case_id: str | None = None
    binding_confidence: float | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AmountSemantics:
    kind: str = "none"
    raw_amount: int | None = None
    raw_text: str | None = None
    amount_confidence: float | None = None
    needs_catalog_resolution: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PaymentSignal:
    kind: str = "none"
    confidence: float = 0.0
    evidence_text: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PartyHint:
    role: str
    name: str
    confidence: float | None = None
    source_text: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class NeedMoreContext:
    required: bool = False
    min_additional_messages: int = 0
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class IntentEpisodeEvaluation:
    start_index: int
    end_index: int
    intent: IntentType
    confidence: float
    case_binding: CaseBindingHint
    amount_semantics: AmountSemantics
    payment_signal: PaymentSignal
    party_hints: list[PartyHint] = field(default_factory=list)
    customer_display_name: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["intent"] = self.intent.value
        return payload


@dataclass(slots=True)
class IntentLlmEvaluation:
    window_action: str
    intent: IntentType
    intent_confidence: float
    trigger_reason: str
    consume_strategy: IntentConsumeStrategy
    case_binding: CaseBindingHint
    amount_semantics: AmountSemantics
    payment_signal: PaymentSignal
    party_hints: list[PartyHint]
    needs_more_context: NeedMoreContext
    customer_display_name: str | None = None
    episode_count: int = 1
    episodes: list[IntentEpisodeEvaluation] = field(default_factory=list)

    @property
    def confidence(self) -> float:
        return self.intent_confidence

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["intent"] = self.intent.value
        return payload


class IntentLlmEvaluator:
    def __init__(self, chat_adapter: ChatCompletionProtocol) -> None:
        self.chat_adapter = chat_adapter

    def evaluate(
        self,
        window: CandidateWindow,
        *,
        repair_feedback: dict[str, Any] | None = None,
    ) -> IntentLlmEvaluation:
        content = self.chat_adapter.chat_completion(
            messages=self._messages(window=window, repair_feedback=repair_feedback),
            temperature=0.1,
            max_tokens=1200,
        )
        payload = self._extract_json_object(content)
        self._validate_required_payload(payload)
        episodes = self._coerce_episodes(payload.get("episodes"))
        primary_episode = episodes[0] if episodes else None
        intent = self._coerce_intent(payload.get("intent"), fallback=primary_episode.intent if primary_episode else None)
        intent_confidence = self._coerce_confidence(
            payload.get("intent_confidence", payload.get("confidence")),
            fallback=primary_episode.confidence if primary_episode else 0.5,
        )
        trigger_reason = str(payload.get("trigger_reason") or "llm_candidate_evaluation")
        customer_display_name = self._coerce_optional_string(
            payload.get("customer_display_name"),
            fallback=primary_episode.customer_display_name if primary_episode else None,
        )
        consume_strategy = self._coerce_consume_strategy(
            payload.get("consume_strategy"),
            fallback=self._consume_strategy_from_episode(window=window, episode=primary_episode),
        )
        case_binding = self._coerce_case_binding(
            payload.get("case_binding"),
            fallback=primary_episode.case_binding if primary_episode else None,
        )
        amount_semantics = self._coerce_amount_semantics(
            payload.get("amount_semantics"),
            fallback=primary_episode.amount_semantics if primary_episode else None,
        )
        payment_signal = self._coerce_payment_signal(
            payload.get("payment_signal"),
            fallback=primary_episode.payment_signal if primary_episode else None,
        )
        party_hints = self._coerce_party_hints(
            payload.get("party_hints"),
            fallback=primary_episode.party_hints if primary_episode else None,
        )
        needs_more_context = self._coerce_needs_more_context(payload.get("needs_more_context"))
        window_action = self._coerce_window_action(
            payload.get("window_action"),
            fallback="wait_more" if needs_more_context.required else "process",
        )
        episode_count = self._coerce_episode_count(payload.get("episode_count"), fallback=len(episodes) or 1)
        if window_action == "wait_more":
            consume_strategy = IntentConsumeStrategy(mode="none")
        return IntentLlmEvaluation(
            window_action=window_action,
            intent=intent,
            intent_confidence=intent_confidence,
            trigger_reason=trigger_reason,
            customer_display_name=customer_display_name,
            consume_strategy=consume_strategy,
            case_binding=case_binding,
            amount_semantics=amount_semantics,
            payment_signal=payment_signal,
            party_hints=party_hints,
            needs_more_context=needs_more_context,
            episode_count=episode_count,
            episodes=episodes,
        )

    def _messages(
        self,
        *,
        window: CandidateWindow,
        repair_feedback: dict[str, Any] | None,
    ) -> list[dict[str, str]]:
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": self._user_prompt(window)},
        ]
        repair_prompt = self._repair_prompt(repair_feedback)
        if repair_prompt is not None:
            messages.append({"role": "user", "content": repair_prompt})
        return messages

    @staticmethod
    def _system_prompt() -> str:
        return (
            "你是保险出单群聊的语义评估器。"
            "你的任务不是只做粗分类，而是要判断当前窗口是否可处理、是否需要等待更多消息、"
            "是否需要拆分前后两段业务，并输出完整 JSON。"
            'window_action 只能是: "process", "wait_more", "split_required", "ambiguous", "manual_review"。'
            'intent 只能是: "new_issuance_request", "supplementary_material", "payment_related", '
            '"status_inquiry", "casual_chat", "unknown"。'
            "身份证、行驶证、合格证是最强业务信号；手机号和金额是次强但明确的业务信号。"
            "单独出现的 200/300 默认更像意外险金额，不要默认判成 ambiguous。"
            "多 open case 且无法安全绑定时，不要猜测具体 case。"
            "输出必须是单个 JSON 对象，不能有额外解释、markdown、代码块。"
            "所有顶层字段都必须出现，不能省略；如果没有值，必须填 null、none、[]、0 或 false。"
            "顶层 intent、case_binding、amount_semantics、payment_signal 必须可直接消费，"
            "不要只写在 episodes 里而省略顶层。"
            "如果只有一个 episode，则顶层字段必须与该 episode 保持一致。"
            "金额规则：出现“加300”“300”“意外险300”等金额补充时，优先输出 amount_semantics.kind=accident_addon。"
            "意外险金额通常是 100 的倍数，常见有效取值是 200、300、400；不要把 260、350 这类非常规金额轻易判成 accident_addon。"
            "支付规则：如果支付截图 OCR 或文本出现“付款成功/已支付/微信支付/交易单号/转账成功”等证据，"
            "intent 优先为 payment_related，payment_signal.kind 优先为 payment_screenshot、payment_evidence 或 paid_text。"
        )

    def _user_prompt(self, window: CandidateWindow) -> str:
        event_summaries = [
            {
                "event_id": event.id,
                "captured_at": event.captured_at.isoformat(),
                "message_type": event.message_type.value,
                "text_preview": event.text_preview,
                "raw_title": (event.raw_payload or {}).get("title"),
            }
            for event in window.events
        ]
        recent_context = [
            {
                "event_id": event.id,
                "captured_at": event.captured_at.isoformat(),
                "message_type": event.message_type.value,
                "text_preview": event.text_preview,
                "raw_title": (event.raw_payload or {}).get("title"),
            }
            for event in window.recent_processed_events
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
            "primary_pending_events": event_summaries,
            "recent_processed_context": recent_context,
            "open_case_summaries": window.open_case_summaries,
            "payment_delivery_context": window.payment_delivery_context,
            "trigger_reasons": window.trigger_reasons,
            "recognized_doc_types": window.recognized_doc_types,
            "ocr_results": ocr_summaries,
            "instructions": {
                "domain_hint": "这是专门的保险出单群，OCR 有效证照与业务关键词是并列信号。",
                "signal_priority": [
                    "身份证/行驶证/合格证 = 最强信号",
                    "手机号/金额 = 次强但明确的业务信号",
                ],
                "decision_rules": [
                    "如果当前信息不足，请返回 wait_more，不要硬猜",
                    "如果当前窗口里明显混入两段业务，请返回 split_required，并只消费前一段",
                    "如果单独出现 200/300，默认优先解释为意外险金额",
                    "如果 open case 不止一个且无法安全绑定，请返回 ambiguous 或 case_binding=ambiguous",
                    "如果出现“加300”“300”“意外险300”等金额补充，优先输出 supplementary_material 或与 open case 对齐的补充语义，同时填写 amount_semantics.kind=accident_addon 和 raw_amount",
                    "意外险金额通常是 100 的倍数，常见有效取值是 200、300、400；不要把非常规金额轻易落成 accident_addon",
                    "如果支付截图 OCR 或文本出现“付款成功/已支付/微信支付/交易单号/转账成功”，优先输出 intent=payment_related，并填写 payment_signal.kind，不要留成 none",
                    "所有顶层字段必须出现；不要只在 episodes 里写，顶层留空",
                ],
                "required_top_level_keys": [
                    "window_action",
                    "intent",
                    "intent_confidence",
                    "trigger_reason",
                    "customer_display_name",
                    "consume_strategy",
                    "case_binding",
                    "amount_semantics",
                    "payment_signal",
                    "party_hints",
                    "needs_more_context",
                    "episode_count",
                    "episodes",
                ],
                "required_defaults": {
                    "customer_display_name": None,
                    "consume_strategy": {
                        "mode": "all_primary_pending",
                        "through_event_id": None,
                        "event_ids": [],
                    },
                    "case_binding": {
                        "mode": "ambiguous",
                        "target_case_id": None,
                        "binding_confidence": None,
                        "reason": None,
                    },
                    "amount_semantics": {
                        "kind": "none",
                        "raw_amount": None,
                        "raw_text": None,
                        "amount_confidence": None,
                        "needs_catalog_resolution": False,
                    },
                    "payment_signal": {
                        "kind": "none",
                        "confidence": 0.0,
                        "evidence_text": None,
                    },
                    "party_hints": [],
                    "needs_more_context": {
                        "required": False,
                        "min_additional_messages": 0,
                        "reason": None,
                    },
                    "episode_count": 1,
                    "episodes": [],
                },
                "output_schema": {
                    "window_action": 'process|wait_more|split_required|ambiguous|manual_review',
                    "intent": 'new_issuance_request|supplementary_material|payment_related|status_inquiry|casual_chat|unknown',
                    "intent_confidence": "float",
                    "trigger_reason": "string",
                    "customer_display_name": "string|null",
                    "consume_strategy": {
                        "mode": "all_primary_pending|through_event_id|event_ids|none",
                        "through_event_id": "string|null",
                        "event_ids": "string[]",
                    },
                    "case_binding": {
                        "mode": "create_new_case|update_existing_case|payment_for_existing_case|status_for_existing_case|ambiguous",
                        "target_case_id": "string|null",
                        "binding_confidence": "float|null",
                        "reason": "string|null",
                    },
                    "amount_semantics": {
                        "kind": "accident_addon|total_quote|ambiguous|none",
                        "raw_amount": "int|null",
                        "raw_text": "string|null",
                        "amount_confidence": "float|null",
                        "needs_catalog_resolution": "bool",
                    },
                    "payment_signal": {
                        "kind": "none|paid_text|payment_screenshot|payment_evidence|payment_query|qr_request|duplicate_payment_status",
                        "confidence": "float",
                        "evidence_text": "string|null",
                    },
                    "party_hints": [
                        {
                            "role": "string",
                            "name": "string",
                            "confidence": "float|null",
                            "source_text": "string|null",
                        }
                    ],
                    "needs_more_context": {
                        "required": "bool",
                        "min_additional_messages": "int",
                        "reason": "string|null",
                    },
                    "episode_count": "int",
                    "episodes": [
                        {
                            "start_index": "int",
                            "end_index": "int",
                            "intent": 'new_issuance_request|supplementary_material|payment_related|status_inquiry|casual_chat|unknown',
                            "confidence": "float",
                            "case_binding": "same-as-top-level-case_binding",
                            "amount_semantics": "same-as-top-level-amount_semantics",
                            "payment_signal": "same-as-top-level-payment_signal",
                            "party_hints": "same-as-top-level-party_hints",
                            "customer_display_name": "string|null",
                        }
                    ],
                },
                "few_shots": [
                    {
                        "name": "amount_addon_followup",
                        "input": {
                            "recent_processed_context": [
                                {"text_preview": "意外险也要"}
                            ],
                            "primary_pending_events": [
                                {"event_id": "evt-demo-amount", "message_type": "text", "text_preview": "加300"}
                            ],
                            "open_case_summaries": [
                                {
                                    "case_id": "case-demo-amount",
                                    "status": "ready_for_underwriting",
                                    "accident_insurance_amount": 200,
                                    "received_materials": ["id_card", "vehicle_license"],
                                    "missing_materials": [],
                                }
                            ],
                        },
                        "output": {
                            "window_action": "process",
                            "intent": "supplementary_material",
                            "intent_confidence": 0.95,
                            "trigger_reason": "amount_addon_followup",
                            "customer_display_name": None,
                            "consume_strategy": {
                                "mode": "all_primary_pending",
                                "through_event_id": None,
                                "event_ids": [],
                            },
                            "case_binding": {
                                "mode": "update_existing_case",
                                "target_case_id": "case-demo-amount",
                                "binding_confidence": 0.93,
                                "reason": "single open case with explicit addon amount update",
                            },
                            "amount_semantics": {
                                "kind": "accident_addon",
                                "raw_amount": 300,
                                "raw_text": "加300",
                                "amount_confidence": 0.98,
                                "needs_catalog_resolution": False,
                            },
                            "payment_signal": {
                                "kind": "none",
                                "confidence": 0.0,
                                "evidence_text": None,
                            },
                            "party_hints": [],
                            "needs_more_context": {
                                "required": False,
                                "min_additional_messages": 0,
                                "reason": None,
                            },
                            "episode_count": 1,
                            "episodes": [
                                {
                                    "start_index": 0,
                                    "end_index": 0,
                                    "intent": "supplementary_material",
                                    "confidence": 0.95,
                                    "case_binding": {
                                        "mode": "update_existing_case",
                                        "target_case_id": "case-demo-amount",
                                        "binding_confidence": 0.93,
                                        "reason": "single open case with explicit addon amount update",
                                    },
                                    "amount_semantics": {
                                        "kind": "accident_addon",
                                        "raw_amount": 300,
                                        "raw_text": "加300",
                                        "amount_confidence": 0.98,
                                        "needs_catalog_resolution": False,
                                    },
                                    "payment_signal": {
                                        "kind": "none",
                                        "confidence": 0.0,
                                        "evidence_text": None,
                                    },
                                    "party_hints": [],
                                    "customer_display_name": None,
                                }
                            ],
                        },
                    },
                    {
                        "name": "payment_screenshot_after_qr",
                        "input": {
                            "primary_pending_events": [
                                {"event_id": "evt-demo-pay", "message_type": "image", "text_preview": None}
                            ],
                            "open_case_summaries": [
                                {
                                    "case_id": "case-demo-pay",
                                    "status": "payment_qr_sent",
                                    "received_materials": ["id_card", "vehicle_license"],
                                    "missing_materials": [],
                                }
                            ],
                            "ocr_results": [
                                {
                                    "event_id": "evt-demo-pay",
                                    "doc_type": "other",
                                    "fields": {"text": "微信支付 付款成功 交易单号123456"},
                                }
                            ],
                        },
                        "output": {
                            "window_action": "process",
                            "intent": "payment_related",
                            "intent_confidence": 0.97,
                            "trigger_reason": "payment_screenshot_after_qr",
                            "customer_display_name": None,
                            "consume_strategy": {
                                "mode": "all_primary_pending",
                                "through_event_id": None,
                                "event_ids": [],
                            },
                            "case_binding": {
                                "mode": "payment_for_existing_case",
                                "target_case_id": "case-demo-pay",
                                "binding_confidence": 0.95,
                                "reason": "payment evidence matches the only open case after qr delivery",
                            },
                            "amount_semantics": {
                                "kind": "none",
                                "raw_amount": None,
                                "raw_text": None,
                                "amount_confidence": None,
                                "needs_catalog_resolution": False,
                            },
                            "payment_signal": {
                                "kind": "payment_screenshot",
                                "confidence": 0.99,
                                "evidence_text": "微信支付 付款成功 交易单号123456",
                            },
                            "party_hints": [],
                            "needs_more_context": {
                                "required": False,
                                "min_additional_messages": 0,
                                "reason": None,
                            },
                            "episode_count": 1,
                            "episodes": [
                                {
                                    "start_index": 0,
                                    "end_index": 0,
                                    "intent": "payment_related",
                                    "confidence": 0.97,
                                    "case_binding": {
                                        "mode": "payment_for_existing_case",
                                        "target_case_id": "case-demo-pay",
                                        "binding_confidence": 0.95,
                                        "reason": "payment evidence matches the only open case after qr delivery",
                                    },
                                    "amount_semantics": {
                                        "kind": "none",
                                        "raw_amount": None,
                                        "raw_text": None,
                                        "amount_confidence": None,
                                        "needs_catalog_resolution": False,
                                    },
                                    "payment_signal": {
                                        "kind": "payment_screenshot",
                                        "confidence": 0.99,
                                        "evidence_text": "微信支付 付款成功 交易单号123456",
                                    },
                                    "party_hints": [],
                                    "customer_display_name": None,
                                }
                            ],
                        },
                    },
                ],
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _repair_prompt(repair_feedback: dict[str, Any] | None) -> str | None:
        if not repair_feedback:
            return None
        missing_top_level = repair_feedback.get("missing_top_level_keys") or []
        missing_nested = repair_feedback.get("missing_nested_keys") or {}
        repair_payload = {
            "repair_mode": True,
            "issue": "上一次输出缺少必填字段，无法进入业务链路。",
            "missing_top_level_keys": missing_top_level,
            "missing_nested_keys": missing_nested,
            "requirements": [
                "这次必须返回单个 JSON 对象，不要输出任何解释。",
                "所有顶层字段都必须出现，即使没有值也要填 null、none、[]、0 或 false。",
                "顶层 consume_strategy、case_binding、amount_semantics、payment_signal、needs_more_context 必须完整。",
            ],
        }
        return json.dumps(repair_payload, ensure_ascii=False, indent=2)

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
    def _validate_required_payload(payload: dict[str, Any]) -> None:
        missing_top_level = [key for key in REQUIRED_TOP_LEVEL_KEYS if key not in payload]
        missing_nested: dict[str, list[str]] = {}
        for key, required_keys in REQUIRED_OBJECT_KEYS.items():
            value = payload.get(key)
            if not isinstance(value, dict):
                missing_nested[key] = list(required_keys)
                continue
            nested_missing = [nested_key for nested_key in required_keys if nested_key not in value]
            if nested_missing:
                missing_nested[key] = nested_missing
        if missing_top_level or missing_nested:
            fragments: list[str] = []
            if missing_top_level:
                fragments.append(f"missing top-level keys: {missing_top_level}")
            if missing_nested:
                fragments.append(f"missing nested keys: {missing_nested}")
            raise LlmContractError(
                message=f"LLM response contract violation ({'; '.join(fragments)})",
                missing_top_level_keys=missing_top_level,
                missing_nested_keys=missing_nested,
            )

    @staticmethod
    def _coerce_intent(value: object, *, fallback: IntentType | None = None) -> IntentType:
        if value is None and fallback is not None:
            return fallback
        try:
            return IntentType(str(value))
        except ValueError:
            raise OpenRouterError(f"LLM returned unsupported intent: {value!r}") from None

    @staticmethod
    def _coerce_confidence(value: object, *, fallback: float = 0.5) -> float:
        try:
            confidence = float(value)
        except (TypeError, ValueError):
            confidence = fallback
        return max(0.0, min(1.0, confidence))

    @staticmethod
    def _coerce_optional_string(value: object, *, fallback: str | None = None) -> str | None:
        if isinstance(value, str) and value.strip():
            return value.strip()
        return fallback

    @staticmethod
    def _coerce_window_action(value: object, *, fallback: str = "process") -> str:
        normalized = str(value or fallback).strip().lower()
        if normalized not in VALID_WINDOW_ACTIONS:
            return fallback
        return normalized

    @staticmethod
    def _coerce_episode_count(value: object, *, fallback: int) -> int:
        try:
            count = int(value)
        except (TypeError, ValueError):
            return max(0, fallback)
        return max(0, count)

    @staticmethod
    def _coerce_consume_strategy(
        value: object,
        *,
        fallback: IntentConsumeStrategy | None = None,
    ) -> IntentConsumeStrategy:
        if isinstance(value, IntentConsumeStrategy):
            return value
        if not isinstance(value, dict):
            return fallback or IntentConsumeStrategy()
        mode = str(value.get("mode") or "all_primary_pending").strip().lower()
        if mode not in VALID_CONSUME_MODES:
            mode = "all_primary_pending"
        event_ids = value.get("event_ids")
        return IntentConsumeStrategy(
            mode=mode,
            through_event_id=IntentLlmEvaluator._coerce_optional_string(value.get("through_event_id")),
            event_ids=[str(item) for item in event_ids if str(item).strip()] if isinstance(event_ids, list) else [],
        )

    @staticmethod
    def _coerce_case_binding(value: object, *, fallback: CaseBindingHint | None = None) -> CaseBindingHint:
        if isinstance(value, CaseBindingHint):
            return value
        if not isinstance(value, dict):
            return fallback or CaseBindingHint()
        mode = str(value.get("mode") or "ambiguous").strip().lower()
        if mode not in VALID_CASE_BINDING_MODES:
            mode = "ambiguous"
        return CaseBindingHint(
            mode=mode,
            target_case_id=IntentLlmEvaluator._coerce_optional_string(value.get("target_case_id")),
            binding_confidence=IntentLlmEvaluator._coerce_confidence(value.get("binding_confidence"), fallback=0.0)
            if value.get("binding_confidence") is not None
            else None,
            reason=IntentLlmEvaluator._coerce_optional_string(value.get("reason")),
        )

    @staticmethod
    def _coerce_amount_semantics(
        value: object,
        *,
        fallback: AmountSemantics | None = None,
    ) -> AmountSemantics:
        if isinstance(value, AmountSemantics):
            return value
        if not isinstance(value, dict):
            return fallback or AmountSemantics()
        kind = str(value.get("kind") or value.get("expression_type") or "none").strip().lower()
        if kind not in VALID_AMOUNT_KINDS:
            kind = "none"
        raw_amount = value.get("raw_amount")
        try:
            coerced_raw_amount = int(raw_amount) if raw_amount is not None else None
        except (TypeError, ValueError):
            coerced_raw_amount = None
        return AmountSemantics(
            kind=kind,
            raw_amount=coerced_raw_amount,
            raw_text=IntentLlmEvaluator._coerce_optional_string(value.get("raw_text")),
            amount_confidence=IntentLlmEvaluator._coerce_confidence(value.get("amount_confidence"), fallback=0.0)
            if value.get("amount_confidence") is not None
            else None,
            needs_catalog_resolution=bool(value.get("needs_catalog_resolution")) if kind == "total_quote" else False,
        )

    @staticmethod
    def _coerce_payment_signal(
        value: object,
        *,
        fallback: PaymentSignal | None = None,
    ) -> PaymentSignal:
        if isinstance(value, PaymentSignal):
            return value
        if not isinstance(value, dict):
            return fallback or PaymentSignal()
        kind = str(value.get("kind") or value.get("type") or "none").strip().lower()
        if kind not in VALID_PAYMENT_KINDS:
            kind = "none"
        return PaymentSignal(
            kind=kind,
            confidence=IntentLlmEvaluator._coerce_confidence(value.get("confidence"), fallback=0.0),
            evidence_text=IntentLlmEvaluator._coerce_optional_string(
                value.get("evidence_text"),
                fallback=IntentLlmEvaluator._coerce_optional_string(value.get("source_text")),
            ),
        )

    @staticmethod
    def _coerce_party_hints(
        value: object,
        *,
        fallback: list[PartyHint] | None = None,
    ) -> list[PartyHint]:
        if isinstance(value, list):
            hints: list[PartyHint] = []
            for item in value:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "unknown").strip() or "unknown"
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                confidence = (
                    IntentLlmEvaluator._coerce_confidence(item.get("confidence"), fallback=0.0)
                    if item.get("confidence") is not None
                    else None
                )
                hints.append(
                    PartyHint(
                        role=role,
                        name=name,
                        confidence=confidence,
                        source_text=IntentLlmEvaluator._coerce_optional_string(item.get("source_text")),
                    )
                )
            return hints
        return list(fallback or [])

    @staticmethod
    def _coerce_needs_more_context(value: object) -> NeedMoreContext:
        if not isinstance(value, dict):
            return NeedMoreContext()
        try:
            min_additional_messages = int(value.get("min_additional_messages") or 0)
        except (TypeError, ValueError):
            min_additional_messages = 0
        return NeedMoreContext(
            required=bool(value.get("required")),
            min_additional_messages=max(0, min_additional_messages),
            reason=IntentLlmEvaluator._coerce_optional_string(value.get("reason")),
        )

    @staticmethod
    def _coerce_episodes(value: object) -> list[IntentEpisodeEvaluation]:
        if not isinstance(value, list):
            return []
        episodes: list[IntentEpisodeEvaluation] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            try:
                start_index = int(item.get("start_index") or 0)
                end_index = int(item.get("end_index") or 0)
            except (TypeError, ValueError):
                continue
            intent = IntentLlmEvaluator._coerce_intent(item.get("intent"), fallback=IntentType.UNKNOWN)
            episodes.append(
                IntentEpisodeEvaluation(
                    start_index=max(0, start_index),
                    end_index=max(0, end_index),
                    intent=intent,
                    confidence=IntentLlmEvaluator._coerce_confidence(item.get("confidence"), fallback=0.5),
                    case_binding=IntentLlmEvaluator._coerce_case_binding(item.get("case_binding")),
                    amount_semantics=IntentLlmEvaluator._coerce_amount_semantics(item.get("amount_semantics")),
                    payment_signal=IntentLlmEvaluator._coerce_payment_signal(item.get("payment_signal")),
                    party_hints=IntentLlmEvaluator._coerce_party_hints(item.get("party_hints")),
                    customer_display_name=IntentLlmEvaluator._coerce_optional_string(item.get("customer_display_name")),
                )
            )
        return episodes

    @staticmethod
    def _consume_strategy_from_episode(
        *,
        window: CandidateWindow,
        episode: IntentEpisodeEvaluation | None,
    ) -> IntentConsumeStrategy:
        if episode is None:
            return IntentConsumeStrategy()
        if not window.events:
            return IntentConsumeStrategy(mode="none")
        end_index = min(max(episode.end_index, 0), len(window.events) - 1)
        return IntentConsumeStrategy(mode="through_event_id", through_event_id=window.events[end_index].id)
