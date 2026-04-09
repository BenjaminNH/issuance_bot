from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus, IntentType
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OcrResult
from issuance_bot.infra.db.repositories import IntentRepository
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.candidate_window import CandidateWindow, CandidateWindowBuilder
from issuance_bot.services.case_requirements import (
    CaseRequirementsBuilder,
    extract_explicit_accident_amount_from_texts,
)
from issuance_bot.services.intent_llm_evaluator import (
    AmountSemantics,
    CaseBindingHint,
    IntentConsumeStrategy,
    IntentLlmEvaluation,
    LlmContractError,
    NeedMoreContext,
    PaymentSignal,
)
from issuance_bot.services.product_line_rules import ProductLineRuleSet, build_product_line_ruleset

OPEN_CASE_NEW_START_KEYWORDS = (
    "再出一单",
    "再来一单",
    "再出",
    "还有一台",
    "还有个车",
    "另一台",
    "另一个客户",
)
PAYMENT_CASE_STATUSES = {
    CaseStatus.AWAITING_PAYMENT,
    CaseStatus.PAYMENT_QR_SENT,
    CaseStatus.AWAITING_POLICY_EMAIL,
}
PAYMENT_OCR_HINT_KEYWORDS = (
    "微信支付",
    "付款成功",
    "收款方",
    "交易单号",
    "支付凭证",
    "扫码支付",
)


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
    customer_display_name: str | None = None


@dataclass(slots=True)
class IntentRuleEngine:
    db_session: Session
    settings: AppSettings | None = None
    repository: IntentRepository = field(init=False)
    candidate_builder: CandidateWindowBuilder = field(init=False)
    case_requirements_builder: CaseRequirementsBuilder = field(init=False)
    product_line_rules: ProductLineRuleSet = field(init=False)
    llm_evaluator: Any | None = None
    allow_rule_fallback_on_llm_error: bool = False

    def __post_init__(self) -> None:
        self.repository = IntentRepository(self.db_session)
        insurance_product_line = self.settings.insurance_product_line if self.settings is not None else "motorcycle"
        default_accident_insurance_amount = (
            int(self.settings.default_accident_insurance_amount) if self.settings is not None else 200
        )
        self.product_line_rules = build_product_line_ruleset(
            insurance_product_line=insurance_product_line,
            default_accident_insurance_amount=default_accident_insurance_amount,
        )
        self.candidate_builder = CandidateWindowBuilder(
            self.db_session,
            keyword_signals=self.product_line_rules.issuance_keywords,
            document_signals=self.product_line_rules.document_signals,
            payment_signals=self.product_line_rules.payment_keywords,
        )
        requirements_config = self.product_line_rules.case_requirements_config()
        self.case_requirements_builder = CaseRequirementsBuilder(config=requirements_config)

    def process_session(self, *, session_id: str, window_size: int) -> dict[str, object]:
        window = self.candidate_builder.build_for_session(session_id=session_id, window_size=window_size)
        if window is None:
            return {"status": "noop", "session_id": session_id, "intent": IntentType.UNKNOWN.value}

        analyzed_event_ids = [event.id for event in window.events]
        ocr_results = window.ocr_results
        open_case = window.open_case
        window_start = window.events[0].captured_at
        window_end = window.events[-1].captured_at
        prompt_excerpt = window.prompt_excerpt
        run_payload = {
            "session_id": session_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "event_ids": analyzed_event_ids,
        }
        intent_run_id = _stable_id("intent", run_payload)

        if window.should_defer_until_ocr:
            self.repository.create_intent_run(
                intent_run_id=intent_run_id,
                session_id=session_id,
                case_id=open_case.id if open_case is not None else None,
                window_start=window_start,
                window_end=window_end,
                trigger_reason="|".join(window.trigger_reasons),
                result_intent=IntentType.UNKNOWN,
                execution_status="awaiting_ocr",
                window_action="wait_more",
                episode_count=0,
                used_rule_fallback=False,
                confidence=None,
                prompt_excerpt=prompt_excerpt,
                llm_error=None,
                analyzed_event_ids_json=analyzed_event_ids,
                consumed_event_ids_json=[],
                analysis_summary_json={
                    "trigger_reasons": list(window.trigger_reasons),
                    "pending_ocr_media": window.has_pending_ocr_media,
                },
                fallback_preview_json=None,
            )
            self.db_session.commit()
            return {
                "status": "awaiting_ocr",
                "session_id": session_id,
                "intent": IntentType.UNKNOWN.value,
                "trigger_reasons": window.trigger_reasons,
                "pending_ocr_media": window.has_pending_ocr_media,
                "processed_event_count": 0,
            }

        analysis, rule_decision, llm_failure, llm_diagnostics = self._evaluate_window(window)
        if analysis is None:
            fallback_preview = {
                "intent": rule_decision.intent.value,
                "confidence": rule_decision.confidence,
                "trigger_reason": rule_decision.trigger_reason,
            }
            self.repository.create_intent_run(
                intent_run_id=intent_run_id,
                session_id=session_id,
                case_id=None,
                window_start=window_start,
                window_end=window_end,
                trigger_reason="|".join(window.trigger_reasons),
                result_intent=IntentType.UNKNOWN,
                execution_status="llm_confirmation_required",
                window_action="manual_review",
                episode_count=0,
                used_rule_fallback=False,
                confidence=None,
                prompt_excerpt=prompt_excerpt,
                llm_error=str(llm_failure["error"]) if llm_failure is not None else None,
                analyzed_event_ids_json=analyzed_event_ids,
                consumed_event_ids_json=[],
                analysis_summary_json=self._compose_analysis_summary(
                    llm_diagnostics=llm_diagnostics,
                ),
                fallback_preview_json=fallback_preview,
            )
            self.db_session.commit()
            return {
                "status": "llm_confirmation_required",
                "session_id": session_id,
                "intent": IntentType.UNKNOWN.value,
                "trigger_reasons": window.trigger_reasons,
                "llm_error": llm_failure["error"] if llm_failure is not None else None,
                "fallback_preview": fallback_preview,
                "llm_diagnostics": llm_diagnostics,
                "processed_event_count": 0,
            }

        if analysis.window_action == "wait_more" or analysis.needs_more_context.required:
            self.repository.create_intent_run(
                intent_run_id=intent_run_id,
                session_id=session_id,
                case_id=open_case.id if open_case is not None else None,
                window_start=window_start,
                window_end=window_end,
                trigger_reason=analysis.trigger_reason,
                result_intent=analysis.intent,
                execution_status="waiting_more_context",
                window_action="wait_more",
                episode_count=analysis.episode_count,
                used_rule_fallback=llm_failure is not None,
                confidence=analysis.intent_confidence,
                prompt_excerpt=prompt_excerpt,
                llm_error=str(llm_failure["error"]) if llm_failure is not None else None,
                analyzed_event_ids_json=analyzed_event_ids,
                consumed_event_ids_json=[],
                analysis_summary_json=self._compose_analysis_summary(
                    analysis=analysis,
                    llm_diagnostics=llm_diagnostics,
                ),
                fallback_preview_json=llm_failure["fallback_preview"] if llm_failure is not None else None,
            )
            self.db_session.commit()
            return {
                "status": "waiting_more_context",
                "session_id": session_id,
                "intent": analysis.intent.value,
                "trigger_reasons": window.trigger_reasons,
                "llm_diagnostics": llm_diagnostics,
                "processed_event_count": 0,
            }

        if window.has_multiple_open_cases and analysis.case_binding.mode != "create_new_case":
            fallback_preview = {
                "intent": analysis.intent.value,
                "trigger_reason": analysis.trigger_reason,
                "candidate_case_ids": [case.id for case in window.open_cases],
            }
            self.repository.create_intent_run(
                intent_run_id=intent_run_id,
                session_id=session_id,
                case_id=None,
                window_start=window_start,
                window_end=window_end,
                trigger_reason="open_case_ambiguous",
                result_intent=IntentType.UNKNOWN,
                execution_status="open_case_ambiguous",
                window_action=analysis.window_action,
                episode_count=analysis.episode_count,
                used_rule_fallback=llm_failure is not None,
                confidence=analysis.intent_confidence,
                prompt_excerpt=prompt_excerpt,
                llm_error=str(llm_failure["error"]) if llm_failure is not None else None,
                analyzed_event_ids_json=analyzed_event_ids,
                consumed_event_ids_json=analyzed_event_ids,
                analysis_summary_json=self._compose_analysis_summary(
                    analysis=analysis,
                    llm_diagnostics=llm_diagnostics,
                ),
                fallback_preview_json=fallback_preview,
            )
            self.repository.mark_events_processed(event_ids=analyzed_event_ids)
            self.db_session.commit()
            return {
                "status": "open_case_ambiguous",
                "session_id": session_id,
                "intent": IntentType.UNKNOWN.value,
                "trigger_reasons": window.trigger_reasons,
                "route": "open_case_ambiguous",
                "fallback_preview": fallback_preview,
                "processed_event_count": len(analyzed_event_ids),
            }

        consumed_events = self._resolve_consumed_events(window=window, analysis=analysis)
        consumed_event_ids = [event.id for event in consumed_events]
        effective_events = consumed_events or list(window.events)
        effective_ocr_results = self._ocr_results_for_event_ids(
            window=window,
            event_ids=[event.id for event in effective_events],
        )
        decision = IntentDecision(
            intent=analysis.intent,
            confidence=analysis.intent_confidence,
            trigger_reason=analysis.trigger_reason,
            customer_display_name=analysis.customer_display_name,
        )
        customer_display_name = decision.customer_display_name or _extract_customer_name(effective_ocr_results)

        case_requirements = self.case_requirements_builder.build(
            events=effective_events,
            ocr_results=effective_ocr_results,
            existing_case=open_case,
            amount_semantics=analysis.amount_semantics.as_dict(),
            llm_party_hints=[hint.as_dict() for hint in analysis.party_hints],
            payment_signal=analysis.payment_signal.as_dict(),
        )
        customer_display_name = customer_display_name or case_requirements.customer_display_name

        open_case_route = "passthrough"
        if analysis.case_binding.mode == "create_new_case":
            open_case_route = "create_new_case"
        elif open_case is not None:
            open_case_route = self._route_open_case_message(
                text_fragments=_collect_texts(effective_events),
                has_material_signal=any(event.message_type.value in {"image", "file"} for event in effective_events),
                has_document_signal=any(
                    (result.doc_type or "").lower() in self.product_line_rules.document_signals
                    for result in effective_ocr_results
                ),
                has_payment_signal=analysis.payment_signal.kind != "none",
                decision=decision,
                case_requirements=case_requirements,
                open_case=open_case,
            )
            if open_case_route == "confirmation_required":
                self.repository.create_intent_run(
                    intent_run_id=intent_run_id,
                    session_id=session_id,
                    case_id=open_case.id,
                    window_start=window_start,
                    window_end=window_end,
                    trigger_reason="open_case_confirmation_required",
                    result_intent=IntentType.UNKNOWN,
                    execution_status="open_case_confirmation_required",
                    window_action=analysis.window_action,
                    episode_count=analysis.episode_count,
                    used_rule_fallback=llm_failure is not None,
                    confidence=analysis.intent_confidence,
                    prompt_excerpt=prompt_excerpt,
                    llm_error=str(llm_failure["error"]) if llm_failure is not None else None,
                    analyzed_event_ids_json=analyzed_event_ids,
                    consumed_event_ids_json=[],
                    analysis_summary_json=self._compose_analysis_summary(
                        analysis=analysis,
                        llm_diagnostics=llm_diagnostics,
                    ),
                    fallback_preview_json={
                        "intent": analysis.intent.value,
                        "trigger_reason": analysis.trigger_reason,
                    },
                )
                self.db_session.commit()
                return {
                    "status": "open_case_confirmation_required",
                    "session_id": session_id,
                    "intent": IntentType.UNKNOWN.value,
                    "trigger_reasons": window.trigger_reasons,
                    "route": "confirmation_required",
                    "fallback_preview": {
                        "intent": analysis.intent.value,
                        "trigger_reason": analysis.trigger_reason,
                    },
                    "processed_event_count": 0,
                }

        effective_intent = decision.intent
        effective_trigger_reason = decision.trigger_reason
        if open_case_route == "create_new_case" and decision.intent != IntentType.NEW_ISSUANCE_REQUEST:
            effective_intent = IntentType.NEW_ISSUANCE_REQUEST
            effective_trigger_reason = "rule_engine:open_case_new_case_start"
        if open_case_route == "create_new_case":
            case_requirements = self.case_requirements_builder.build(
                events=effective_events,
                ocr_results=effective_ocr_results,
                existing_case=None,
                amount_semantics=analysis.amount_semantics.as_dict(),
                llm_party_hints=[hint.as_dict() for hint in analysis.party_hints],
                payment_signal=analysis.payment_signal.as_dict(),
            )
            customer_display_name = decision.customer_display_name or _extract_customer_name(effective_ocr_results)
            customer_display_name = customer_display_name or case_requirements.customer_display_name
            open_case = None

        case_id: str | None = None
        if effective_intent == IntentType.NEW_ISSUANCE_REQUEST:
            case_payload = {
                "session_id": session_id,
                "window_start": window_start.isoformat(),
                "event_id": consumed_event_ids[0] if consumed_event_ids else analyzed_event_ids[0],
            }
            created_case = self.repository.create_issuance_case(
                case_id=_stable_id("case", case_payload),
                session_id=session_id,
                insurance_product_line=case_requirements.insurance_product_line,
                carrier_code=self.product_line_rules.default_carrier_code,
                status=self._resolve_case_status(case_requirements=case_requirements),
                customer_display_name=customer_display_name,
                intent_confidence=decision.confidence,
                accident_insurance_amount=case_requirements.accident_insurance_amount,
                accident_insurance_amount_source=case_requirements.accident_insurance_amount_source,
                required_fields_ready=case_requirements.required_fields_ready,
                required_materials_json=case_requirements.required_materials,
                required_material_specs_json=case_requirements.required_material_specs,
                received_materials_json=case_requirements.received_materials,
                missing_materials_json=case_requirements.missing_materials,
                missing_material_specs_json=case_requirements.missing_material_specs,
                vehicle_profile_json=case_requirements.vehicle_profile,
                extracted_fields_json=case_requirements.extracted_fields,
                field_sources_json=case_requirements.field_sources,
            )
            case_id = created_case.id
        elif effective_intent == IntentType.SUPPLEMENTARY_MATERIAL and open_case is not None:
            amount_override_replan = (
                case_requirements.accident_insurance_amount_source
                in {"chat_explicit", "chat_total_quote_catalog", "llm_accident_addon", "llm_total_quote_catalog"}
                and int(case_requirements.accident_insurance_amount) != int(open_case.accident_insurance_amount)
            )
            self.repository.update_case(
                open_case,
                insurance_product_line=case_requirements.insurance_product_line,
                carrier_code=self.product_line_rules.default_carrier_code,
                status=self._resolve_case_status(
                    case_requirements=case_requirements,
                    existing_status=open_case.status,
                    force_replan=amount_override_replan,
                ),
                intent_confidence=decision.confidence,
                customer_display_name=customer_display_name,
                accident_insurance_amount=case_requirements.accident_insurance_amount,
                accident_insurance_amount_source=case_requirements.accident_insurance_amount_source,
                required_fields_ready=case_requirements.required_fields_ready,
                required_materials_json=case_requirements.required_materials,
                required_material_specs_json=case_requirements.required_material_specs,
                received_materials_json=case_requirements.received_materials,
                missing_materials_json=case_requirements.missing_materials,
                missing_material_specs_json=case_requirements.missing_material_specs,
                vehicle_profile_json=case_requirements.vehicle_profile,
                extracted_fields_json=case_requirements.extracted_fields,
                field_sources_json=case_requirements.field_sources,
            )
            case_id = open_case.id
        elif effective_intent in {IntentType.PAYMENT_RELATED, IntentType.STATUS_INQUIRY} and open_case is not None:
            case_id = open_case.id

        execution_status = "rule_fallback" if llm_failure is not None else "completed"
        if analysis.window_action == "split_required" and consumed_event_ids:
            execution_status = "split_required"
        self.repository.create_intent_run(
            run_id=intent_run_id,
            session_id=session_id,
            case_id=case_id,
            window_start=window_start,
            window_end=window_end,
            trigger_reason=effective_trigger_reason,
            result_intent=effective_intent,
            execution_status=execution_status,
            window_action=analysis.window_action,
            episode_count=analysis.episode_count,
            used_rule_fallback=llm_failure is not None,
            confidence=decision.confidence,
            prompt_excerpt=prompt_excerpt,
            llm_error=str(llm_failure["error"]) if llm_failure is not None else None,
            analyzed_event_ids_json=analyzed_event_ids,
            consumed_event_ids_json=consumed_event_ids,
            analysis_summary_json=self._compose_analysis_summary(
                analysis=analysis,
                llm_diagnostics=llm_diagnostics,
            ),
            fallback_preview_json=llm_failure["fallback_preview"] if llm_failure is not None else None,
        )
        self.repository.mark_events_processed(event_ids=consumed_event_ids)
        self.db_session.commit()

        remaining_event_count = max(len(analyzed_event_ids) - len(consumed_event_ids), 0)
        status = "processed_with_rule_fallback" if llm_failure is not None else "processed"
        if consumed_event_ids and remaining_event_count > 0:
            status = "processed_split"
        return {
            "status": status,
            "session_id": session_id,
            "intent": effective_intent.value,
            "case_id": case_id,
            "processed_event_count": len(consumed_event_ids),
            "remaining_event_count": remaining_event_count,
            "llm_error": llm_failure["error"] if llm_failure is not None else None,
            "llm_diagnostics": llm_diagnostics,
        }

    def _route_open_case_message(
        self,
        *,
        text_fragments: list[str],
        has_material_signal: bool,
        has_document_signal: bool,
        has_payment_signal: bool,
        decision: IntentDecision,
        case_requirements: Any,
        open_case: Any,
    ) -> str:
        if decision.intent == IntentType.PAYMENT_RELATED or has_payment_signal:
            return "passthrough"
        merged_text = "\n".join(text_fragments)
        explicit_amount_update = (
            case_requirements.accident_insurance_amount_source
            in {"chat_explicit", "chat_total_quote_catalog", "llm_accident_addon", "llm_total_quote_catalog"}
            and int(case_requirements.accident_insurance_amount) != int(open_case.accident_insurance_amount)
        )
        has_supplementary_keyword = any(
            keyword in merged_text for keyword in self.product_line_rules.supplementary_keywords
        )
        has_new_case_signal = any(keyword in merged_text for keyword in OPEN_CASE_NEW_START_KEYWORDS)
        missing_materials = set(open_case.missing_materials_json or [])
        received_materials = set(case_requirements.received_materials or [])
        fills_known_missing_materials = bool(missing_materials & received_materials)
        if not fills_known_missing_materials and open_case.missing_material_specs_json:
            for spec in open_case.missing_material_specs_json:
                options = spec.get("missing_material_options") if isinstance(spec, dict) else None
                if not isinstance(options, list):
                    continue
                if any(str(option).strip() in received_materials for option in options):
                    fills_known_missing_materials = True
                    break
        if has_new_case_signal:
            return "create_new_case"
        if explicit_amount_update or has_supplementary_keyword or fills_known_missing_materials:
            return "update_existing_case"
        if (has_material_signal or has_document_signal) and decision.intent in {
            IntentType.SUPPLEMENTARY_MATERIAL,
            IntentType.NEW_ISSUANCE_REQUEST,
        }:
            return "confirmation_required"
        return "passthrough"

    def _evaluate_window(
        self,
        window: CandidateWindow,
    ) -> tuple[IntentLlmEvaluation | None, IntentDecision, dict[str, object] | None, dict[str, Any] | None]:
        rule_decision = self._decide_intent(
            events=window.events,
            ocr_results=window.ocr_results,
            open_case=window.open_case,
        )
        rule_analysis = self._analysis_from_rule_decision(window=window, decision=rule_decision)
        llm_diagnostics = self._build_llm_diagnostics()
        if self.llm_evaluator is not None and window.should_use_llm:
            llm_diagnostics = self._build_llm_diagnostics(llm_used=True)
            try:
                llm_decision = self.llm_evaluator.evaluate(window)
            except LlmContractError as exc:
                llm_diagnostics = self._build_llm_diagnostics(
                    llm_used=True,
                    retry_count=1,
                    repair_attempted=True,
                    repair_succeeded=False,
                    contract_violation=True,
                    missing_top_level_keys=exc.missing_top_level_keys,
                    missing_nested_keys=exc.missing_nested_keys,
                )
                try:
                    llm_decision = self.llm_evaluator.evaluate(
                        window,
                        repair_feedback={
                            "missing_top_level_keys": exc.missing_top_level_keys,
                            "missing_nested_keys": exc.missing_nested_keys,
                        },
                    )
                    llm_diagnostics = self._build_llm_diagnostics(
                        llm_used=True,
                        retry_count=1,
                        repair_attempted=True,
                        repair_succeeded=True,
                        contract_violation=True,
                        missing_top_level_keys=exc.missing_top_level_keys,
                        missing_nested_keys=exc.missing_nested_keys,
                    )
                except Exception as retry_exc:
                    llm_failure = {
                        "error": f"llm_contract_violation_after_retry: {retry_exc}",
                        "fallback_preview": {
                            "intent": rule_decision.intent.value,
                            "confidence": rule_decision.confidence,
                            "trigger_reason": rule_decision.trigger_reason,
                        },
                        "diagnostics": llm_diagnostics,
                    }
                    if not self.allow_rule_fallback_on_llm_error:
                        return None, rule_decision, llm_failure, llm_diagnostics
                    return rule_analysis, rule_decision, llm_failure, llm_diagnostics
            except Exception as exc:
                llm_diagnostics = self._build_llm_diagnostics(llm_used=True)
                llm_failure = {
                    "error": str(exc),
                    "fallback_preview": {
                        "intent": rule_decision.intent.value,
                        "confidence": rule_decision.confidence,
                        "trigger_reason": rule_decision.trigger_reason,
                    },
                    "diagnostics": llm_diagnostics,
                }
                if not self.allow_rule_fallback_on_llm_error:
                    return None, rule_decision, llm_failure, llm_diagnostics
                return rule_analysis, rule_decision, llm_failure, llm_diagnostics
            return llm_decision, rule_decision, None, llm_diagnostics
        return rule_analysis, rule_decision, None, llm_diagnostics

    def _build_llm_diagnostics(
        self,
        *,
        llm_used: bool = False,
        retry_count: int = 0,
        repair_attempted: bool = False,
        repair_succeeded: bool = False,
        contract_violation: bool = False,
        missing_top_level_keys: list[str] | None = None,
        missing_nested_keys: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "llm_used": llm_used,
            "provider": self._resolve_llm_provider_name(),
            "retry_count": retry_count,
            "repair_attempted": repair_attempted,
            "repair_succeeded": repair_succeeded,
            "contract_violation": contract_violation,
            "missing_top_level_keys": list(missing_top_level_keys or []),
            "missing_nested_keys": dict(missing_nested_keys or {}),
        }

    def _resolve_llm_provider_name(self) -> str | None:
        if self.llm_evaluator is None:
            return None
        provider_name = getattr(self.llm_evaluator, "provider_name", None)
        if isinstance(provider_name, str) and provider_name.strip():
            return provider_name.strip()
        chat_adapter = getattr(self.llm_evaluator, "chat_adapter", None)
        provider_name = getattr(chat_adapter, "provider_name", None)
        if isinstance(provider_name, str) and provider_name.strip():
            return provider_name.strip()
        return self.llm_evaluator.__class__.__name__

    @staticmethod
    def _compose_analysis_summary(
        *,
        analysis: IntentLlmEvaluation | None = None,
        llm_diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        summary = analysis.as_dict() if analysis is not None else {}
        if llm_diagnostics is not None:
            summary["llm_diagnostics"] = llm_diagnostics
        return summary or None

    def _analysis_from_rule_decision(
        self,
        *,
        window: CandidateWindow,
        decision: IntentDecision,
    ) -> IntentLlmEvaluation:
        case_binding_mode = "ambiguous"
        if decision.intent == IntentType.NEW_ISSUANCE_REQUEST:
            case_binding_mode = "create_new_case"
        elif decision.intent == IntentType.SUPPLEMENTARY_MATERIAL and window.has_open_case:
            case_binding_mode = "update_existing_case"
        elif decision.intent == IntentType.PAYMENT_RELATED and window.has_open_case:
            case_binding_mode = "payment_for_existing_case"
        elif decision.intent == IntentType.STATUS_INQUIRY and window.has_open_case:
            case_binding_mode = "status_for_existing_case"

        payment_kind = "paid_text" if window.has_payment_signal else "none"
        if decision.intent == IntentType.PAYMENT_RELATED and payment_kind == "none":
            payment_kind = "payment_query"

        return IntentLlmEvaluation(
            window_action="process",
            intent=decision.intent,
            intent_confidence=decision.confidence,
            trigger_reason=decision.trigger_reason,
            customer_display_name=decision.customer_display_name,
            consume_strategy=IntentConsumeStrategy(mode="all_primary_pending"),
            case_binding=CaseBindingHint(mode=case_binding_mode, reason="rule_engine_fallback"),
            amount_semantics=AmountSemantics(kind="none"),
            payment_signal=PaymentSignal(
                kind=payment_kind,
                confidence=0.8 if payment_kind != "none" else 0.0,
            ),
            party_hints=[],
            needs_more_context=NeedMoreContext(required=False, min_additional_messages=0, reason=None),
            episode_count=1,
            episodes=[],
        )

    @staticmethod
    def _resolve_consumed_events(
        *,
        window: CandidateWindow,
        analysis: IntentLlmEvaluation,
    ) -> list[InboundEvent]:
        if analysis.window_action == "wait_more":
            return []
        if analysis.consume_strategy.mode == "none":
            return []
        if analysis.consume_strategy.mode == "all_primary_pending":
            return list(window.events)
        if analysis.consume_strategy.mode == "through_event_id":
            consumed: list[InboundEvent] = []
            for event in window.events:
                consumed.append(event)
                if event.id == analysis.consume_strategy.through_event_id:
                    return consumed
            return []
        if analysis.consume_strategy.mode == "event_ids":
            target_ids = {event_id for event_id in analysis.consume_strategy.event_ids if event_id}
            consumed = []
            for event in window.events:
                if event.id in target_ids:
                    consumed.append(event)
                    continue
                break
            if consumed:
                return consumed
        if analysis.episodes:
            first_episode = analysis.episodes[0]
            if first_episode.start_index > 0:
                return []
            end_index = min(max(first_episode.end_index, 0), len(window.events) - 1)
            return list(window.events[: end_index + 1])
        return list(window.events)

    @staticmethod
    def _ocr_results_for_event_ids(*, window: CandidateWindow, event_ids: list[str]) -> list[OcrResult]:
        collected: list[OcrResult] = []
        for event_id in event_ids:
            collected.extend(window.ocr_results_by_event.get(event_id, []))
        return collected

    def _decide_intent(
        self,
        *,
        events: list[InboundEvent],
        ocr_results: list[OcrResult],
        open_case: IssuanceCase | None,
    ) -> IntentDecision:
        texts = _collect_texts(events)
        merged_text = "\n".join(texts)
        explicit_amount = extract_explicit_accident_amount_from_texts(
            texts,
            premium_catalog=self.product_line_rules.premium_catalog,
            premium_catalog_path=self.product_line_rules.premium_catalog_path,
        )
        has_open_case = open_case is not None
        has_issuance_keyword = any(keyword in merged_text for keyword in self.product_line_rules.issuance_keywords)
        has_supplementary_keyword = any(
            keyword in merged_text for keyword in self.product_line_rules.supplementary_keywords
        )
        has_media_message = any(event.message_type.value in {"image", "file"} for event in events)
        has_doc_signal = any(
            (result.doc_type or "").lower() in self.product_line_rules.document_signals for result in ocr_results
        )
        has_payment_text_signal = any(keyword in merged_text for keyword in self.product_line_rules.payment_keywords)
        has_payment_ocr_signal = self._has_payment_ocr_signal(ocr_results)
        has_payment_media_hint = (
            has_open_case
            and open_case is not None
            and has_media_message
            and open_case.status in PAYMENT_CASE_STATUSES
        )

        if has_open_case and (has_payment_text_signal or has_payment_ocr_signal or has_payment_media_hint):
            return IntentDecision(
                intent=IntentType.PAYMENT_RELATED,
                confidence=0.93 if (has_payment_text_signal or has_payment_ocr_signal) else 0.8,
                trigger_reason="rule_engine:open_case_payment_signal",
            )
        if has_payment_text_signal or has_payment_ocr_signal:
            return IntentDecision(
                intent=IntentType.PAYMENT_RELATED,
                confidence=0.82,
                trigger_reason="rule_engine:payment_signal",
            )
        if has_open_case and explicit_amount is not None:
            return IntentDecision(
                intent=IntentType.SUPPLEMENTARY_MATERIAL,
                confidence=0.9,
                trigger_reason="rule_engine:open_case_parameter_update",
            )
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

    @staticmethod
    def _iter_text_values(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            texts: list[str] = []
            for nested_value in value.values():
                texts.extend(IntentRuleEngine._iter_text_values(nested_value))
            return texts
        if isinstance(value, list):
            texts = []
            for nested_value in value:
                texts.extend(IntentRuleEngine._iter_text_values(nested_value))
            return texts
        return []

    def _has_payment_ocr_signal(self, ocr_results: list[OcrResult]) -> bool:
        keywords = set(self.product_line_rules.payment_keywords) | set(PAYMENT_OCR_HINT_KEYWORDS)
        for result in ocr_results:
            fields = result.fields_json or {}
            for text in self._iter_text_values(fields):
                normalized = str(text).strip()
                if not normalized:
                    continue
                if any(keyword in normalized for keyword in keywords):
                    return True
        return False

    @staticmethod
    def _resolve_case_status(
        *,
        case_requirements: Any,
        existing_status: CaseStatus | None = None,
        force_replan: bool = False,
    ) -> CaseStatus:
        if case_requirements.required_fields_ready:
            return CaseStatus.READY_FOR_UNDERWRITING
        if case_requirements.material_requirements_ready:
            return CaseStatus.AWAITING_REQUIRED_FIELDS
        if force_replan and existing_status == CaseStatus.UNDERWRITING_IN_PROGRESS:
            return CaseStatus.READY_FOR_UNDERWRITING
        return CaseStatus.COLLECTING_MATERIALS
