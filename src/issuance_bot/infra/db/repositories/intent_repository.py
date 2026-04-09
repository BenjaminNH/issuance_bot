from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import CaseStatus, IntentType, ProcessingStatus
from issuance_bot.infra.db.models import InboundEvent, IntentRun, IssuanceCase, MediaAsset, OcrResult, utc_now


TERMINAL_CASE_STATUSES = {CaseStatus.COMPLETED, CaseStatus.FAILED}


@dataclass(slots=True)
class IntentRepository:
    db_session: Session

    def list_candidate_session_ids(self, *, limit: int) -> list[str]:
        statement = (
            select(InboundEvent)
            .where(InboundEvent.processed_status == ProcessingStatus.PENDING)
            .order_by(InboundEvent.captured_at, InboundEvent.id)
        )
        pending_events = list(self.db_session.exec(statement))
        session_ids: list[str] = []
        seen: set[str] = set()
        for event in pending_events:
            if event.session_id in seen:
                continue
            seen.add(event.session_id)
            session_ids.append(event.session_id)
            if len(session_ids) >= limit:
                break
        return session_ids

    def list_pending_events_for_session(self, *, session_id: str, limit: int) -> list[InboundEvent]:
        statement = (
            select(InboundEvent)
            .where(
                InboundEvent.session_id == session_id,
                InboundEvent.processed_status == ProcessingStatus.PENDING,
            )
            .order_by(InboundEvent.captured_at, InboundEvent.id)
            .limit(limit)
        )
        events = list(self.db_session.exec(statement))
        events.sort(
            key=lambda event: (
                event.captured_at,
                int((event.raw_payload or {}).get("window_index", 0) or 0),
                event.id,
            )
        )
        return events

    def list_recent_processed_events_for_session(
        self,
        *,
        session_id: str,
        before: datetime,
        limit: int,
    ) -> list[InboundEvent]:
        statement = (
            select(InboundEvent)
            .where(
                InboundEvent.session_id == session_id,
                InboundEvent.processed_status == ProcessingStatus.COMPLETED,
                InboundEvent.captured_at <= before,
            )
            .order_by(InboundEvent.captured_at.desc(), InboundEvent.id.desc())
            .limit(limit)
        )
        events = list(self.db_session.exec(statement))
        events.sort(
            key=lambda event: (
                event.captured_at,
                int((event.raw_payload or {}).get("window_index", 0) or 0),
                event.id,
            )
        )
        return events

    def list_media_assets_for_event_ids(self, event_ids: list[str]) -> dict[str, list[MediaAsset]]:
        if not event_ids:
            return {}
        statement = select(MediaAsset).where(MediaAsset.event_id.in_(event_ids))
        mapping: dict[str, list[MediaAsset]] = {}
        for media_asset in self.db_session.exec(statement):
            mapping.setdefault(str(media_asset.event_id), []).append(media_asset)
        return mapping

    def list_ocr_results_for_event_ids(self, event_ids: list[str]) -> dict[str, list[OcrResult]]:
        if not event_ids:
            return {}
        statement = (
            select(MediaAsset.event_id, OcrResult)
            .join(OcrResult, OcrResult.media_id == MediaAsset.id)
            .where(MediaAsset.event_id.in_(event_ids))
        )
        mapping: dict[str, list[OcrResult]] = {}
        for event_id, ocr_result in self.db_session.exec(statement):
            mapping.setdefault(str(event_id), []).append(ocr_result)
        return mapping

    def find_open_case_for_session(self, *, session_id: str) -> IssuanceCase | None:
        cases = self.list_open_cases_for_session(session_id=session_id)
        return cases[0] if cases else None

    def list_open_cases_for_session(self, *, session_id: str) -> list[IssuanceCase]:
        statement = (
            select(IssuanceCase)
            .where(
                IssuanceCase.source_session_id == session_id,
                IssuanceCase.status.notin_(TERMINAL_CASE_STATUSES),
            )
            .order_by(IssuanceCase.updated_at.desc(), IssuanceCase.id.desc())
        )
        return list(self.db_session.exec(statement))

    def create_case(
        self,
        *,
        case_id: str,
        session_id: str,
        insurance_product_line: str = "motorcycle",
        carrier_code: str | None = None,
        status: CaseStatus,
        customer_display_name: str | None,
        intent_confidence: float | None,
        accident_insurance_amount: int = 200,
        accident_insurance_amount_source: str = "default",
        required_fields_ready: bool = False,
        required_materials_json: list[str] | None = None,
        required_material_specs_json: list[dict[str, Any]] | None = None,
        received_materials_json: list[str] | None = None,
        missing_materials_json: list[str] | None = None,
        missing_material_specs_json: list[dict[str, Any]] | None = None,
        vehicle_profile_json: dict[str, Any] | None = None,
        extracted_fields_json: dict[str, Any] | None = None,
        field_sources_json: dict[str, Any] | None = None,
    ) -> IssuanceCase:
        now = utc_now()
        issuance_case = IssuanceCase(
            id=case_id,
            source_session_id=session_id,
            insurance_product_line=insurance_product_line,
            carrier_code=carrier_code,
            status=status,
            customer_display_name=customer_display_name,
            intent_confidence=intent_confidence,
            accident_insurance_amount=accident_insurance_amount,
            accident_insurance_amount_source=accident_insurance_amount_source,
            required_fields_ready=required_fields_ready,
            required_materials_json=list(required_materials_json or []),
            required_material_specs_json=list(required_material_specs_json or []),
            received_materials_json=list(received_materials_json or []),
            missing_materials_json=list(missing_materials_json or []),
            missing_material_specs_json=list(missing_material_specs_json or []),
            vehicle_profile_json=dict(vehicle_profile_json or {}),
            extracted_fields_json=dict(extracted_fields_json or {}),
            field_sources_json=dict(field_sources_json or {}),
            updated_at=now,
        )
        self.db_session.add(issuance_case)
        return issuance_case

    def update_case(
        self,
        issuance_case: IssuanceCase,
        *,
        insurance_product_line: str | None = None,
        carrier_code: str | None = None,
        status: CaseStatus | None = None,
        intent_confidence: float | None = None,
        customer_display_name: str | None = None,
        accident_insurance_amount: int | None = None,
        accident_insurance_amount_source: str | None = None,
        required_fields_ready: bool | None = None,
        required_materials_json: list[str] | None = None,
        required_material_specs_json: list[dict[str, Any]] | None = None,
        received_materials_json: list[str] | None = None,
        missing_materials_json: list[str] | None = None,
        missing_material_specs_json: list[dict[str, Any]] | None = None,
        vehicle_profile_json: dict[str, Any] | None = None,
        extracted_fields_json: dict[str, Any] | None = None,
        field_sources_json: dict[str, Any] | None = None,
    ) -> None:
        issuance_case.updated_at = utc_now()
        if insurance_product_line is not None:
            issuance_case.insurance_product_line = insurance_product_line
        if carrier_code is not None:
            issuance_case.carrier_code = carrier_code
        if status is not None:
            issuance_case.status = status
        if intent_confidence is not None:
            issuance_case.intent_confidence = intent_confidence
        if customer_display_name and not issuance_case.customer_display_name:
            issuance_case.customer_display_name = customer_display_name
        if accident_insurance_amount is not None:
            issuance_case.accident_insurance_amount = accident_insurance_amount
        if accident_insurance_amount_source is not None:
            issuance_case.accident_insurance_amount_source = accident_insurance_amount_source
        if required_fields_ready is not None:
            issuance_case.required_fields_ready = required_fields_ready
        if required_materials_json is not None:
            issuance_case.required_materials_json = list(required_materials_json)
        if required_material_specs_json is not None:
            issuance_case.required_material_specs_json = list(required_material_specs_json)
        if received_materials_json is not None:
            issuance_case.received_materials_json = list(received_materials_json)
        if missing_materials_json is not None:
            issuance_case.missing_materials_json = list(missing_materials_json)
        if missing_material_specs_json is not None:
            issuance_case.missing_material_specs_json = list(missing_material_specs_json)
        if vehicle_profile_json is not None:
            issuance_case.vehicle_profile_json = dict(vehicle_profile_json)
        if extracted_fields_json is not None:
            issuance_case.extracted_fields_json = dict(extracted_fields_json)
        if field_sources_json is not None:
            issuance_case.field_sources_json = dict(field_sources_json)
        self.db_session.add(issuance_case)

    def create_intent_run(
        self,
        *,
        intent_run_id: str | None = None,
        run_id: str | None = None,
        session_id: str,
        case_id: str | None,
        window_start: datetime,
        window_end: datetime,
        trigger_reason: str,
        result_intent: IntentType,
        execution_status: str = "completed",
        window_action: str = "process",
        episode_count: int = 1,
        used_rule_fallback: bool = False,
        confidence: float | None,
        prompt_excerpt: str | None,
        llm_error: str | None = None,
        analyzed_event_ids_json: list[str] | None = None,
        consumed_event_ids_json: list[str] | None = None,
        analysis_summary_json: dict[str, Any] | None = None,
        fallback_preview_json: dict[str, Any] | None = None,
    ) -> IntentRun:
        resolved_run_id = intent_run_id or run_id
        if not resolved_run_id:
            raise ValueError("intent_run_id or run_id is required")
        now = utc_now()
        run = self.db_session.get(IntentRun, resolved_run_id)
        if run is None:
            run = IntentRun(
                id=resolved_run_id,
                session_id=session_id,
                case_id=case_id,
                window_start=window_start,
                window_end=window_end,
                trigger_reason=trigger_reason,
                result_intent=result_intent,
                execution_status=execution_status,
                window_action=window_action,
                episode_count=episode_count,
                used_rule_fallback=used_rule_fallback,
                confidence=confidence,
                prompt_excerpt=prompt_excerpt,
                llm_error=llm_error,
                analyzed_event_ids_json=list(analyzed_event_ids_json or []),
                consumed_event_ids_json=list(consumed_event_ids_json or []),
                analysis_summary_json=dict(analysis_summary_json or {}) or None,
                fallback_preview_json=dict(fallback_preview_json or {}) or None,
                updated_at=now,
            )
        else:
            run.session_id = session_id
            run.case_id = case_id
            run.window_start = window_start
            run.window_end = window_end
            run.trigger_reason = trigger_reason
            run.result_intent = result_intent
            run.execution_status = execution_status
            run.window_action = window_action
            run.episode_count = episode_count
            run.used_rule_fallback = used_rule_fallback
            run.confidence = confidence
            run.prompt_excerpt = prompt_excerpt
            run.llm_error = llm_error
            run.analyzed_event_ids_json = list(analyzed_event_ids_json or [])
            run.consumed_event_ids_json = list(consumed_event_ids_json or [])
            run.analysis_summary_json = dict(analysis_summary_json or {}) or None
            run.fallback_preview_json = dict(fallback_preview_json or {}) or None
            run.updated_at = now
        self.db_session.add(run)
        return run

    def mark_events_processed(
        self,
        events: list[InboundEvent] | None = None,
        event_ids: list[str] | None = None,
        *,
        status: ProcessingStatus = ProcessingStatus.COMPLETED,
    ) -> None:
        target_events = events
        if target_events is None and event_ids:
            statement = select(InboundEvent).where(InboundEvent.id.in_(event_ids))
            target_events = list(self.db_session.exec(statement))
        if not target_events:
            return
        for event in target_events:
            event.processed_status = status
            self.db_session.add(event)

    # Backward-compatible aliases while the layer settles.
    def list_pending_session_ids(self, *, limit: int) -> list[str]:
        return self.list_candidate_session_ids(limit=limit)

    def list_ocr_results_by_event_ids(self, *, event_ids: list[str]) -> dict[str, list[OcrResult]]:
        return self.list_ocr_results_for_event_ids(event_ids)

    def create_issuance_case(
        self,
        *,
        case_id: str,
        session_id: str,
        insurance_product_line: str = "motorcycle",
        carrier_code: str | None = None,
        status: CaseStatus,
        customer_display_name: str | None,
        intent_confidence: float | None,
        accident_insurance_amount: int = 200,
        accident_insurance_amount_source: str = "default",
        required_fields_ready: bool = False,
        required_materials_json: list[str] | None = None,
        required_material_specs_json: list[dict[str, Any]] | None = None,
        received_materials_json: list[str] | None = None,
        missing_materials_json: list[str] | None = None,
        missing_material_specs_json: list[dict[str, Any]] | None = None,
        vehicle_profile_json: dict[str, Any] | None = None,
        extracted_fields_json: dict[str, Any] | None = None,
        field_sources_json: dict[str, Any] | None = None,
    ) -> IssuanceCase:
        return self.create_case(
            case_id=case_id,
            session_id=session_id,
            insurance_product_line=insurance_product_line,
            carrier_code=carrier_code,
            status=status,
            customer_display_name=customer_display_name,
            intent_confidence=intent_confidence,
            accident_insurance_amount=accident_insurance_amount,
            accident_insurance_amount_source=accident_insurance_amount_source,
            required_fields_ready=required_fields_ready,
            required_materials_json=required_materials_json,
            required_material_specs_json=required_material_specs_json,
            received_materials_json=received_materials_json,
            missing_materials_json=missing_materials_json,
            missing_material_specs_json=missing_material_specs_json,
            vehicle_profile_json=vehicle_profile_json,
            extracted_fields_json=extracted_fields_json,
            field_sources_json=field_sources_json,
        )
