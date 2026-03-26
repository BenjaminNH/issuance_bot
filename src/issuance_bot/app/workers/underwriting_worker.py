from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.adapters.carrier.bpic_motor import BpicMotorAdapter
from issuance_bot.adapters.carrier.base import CarrierAdapter
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase
from issuance_bot.infra.db.repositories import UnderwritingRepository
from issuance_bot.infra.settings import AppSettings, load_settings


def build_carrier_adapters(settings: AppSettings) -> dict[str, CarrierAdapter]:
    bpic_adapter = BpicMotorAdapter.from_settings(settings)
    return {bpic_adapter.carrier_code: bpic_adapter}


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    adapters = build_carrier_adapters(app_settings)
    bpic_adapter = adapters["bpic_motor"]
    session_health = bpic_adapter.check_session()
    return {
        "worker": "underwriting_worker",
        "status": "configured" if session_health.status != "not_configured" else "partially_configured",
        "capabilities": {
            "name": "underwriting.worker",
            "configured": True,
            "details": "Underwriting worker selects ready cases and hands them to carrier adapters.",
            "carriers": {
                "bpic_motor": {
                    "session_status": session_health.status,
                    "missing_requirements": session_health.missing_requirements,
                }
            },
        },
    }


@dataclass(slots=True)
class UnderwritingWorker:
    db_session: Session
    settings: AppSettings | None = None
    carrier_adapters: dict[str, Any] | None = None
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, limit_cases: int) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="underwriting_worker",
            worker_key="underwriting_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="selecting")
        try:
            repository = UnderwritingRepository(self.db_session)
            app_settings = self.settings or load_settings()
            adapters = self.carrier_adapters or build_carrier_adapters(app_settings)
            cases = repository.list_ready_cases(limit=limit_cases)
            results = [self._process_case(case=case, repository=repository, adapters=adapters) for case in cases]
            self.db_session.commit()
            processed_count = sum(1 for result in results if result["status"] in {"submitted", "awaiting_payment"})
            summary = {
                "worker": "underwriting_worker",
                "status": "completed",
                "selected_count": len(cases),
                "processed_count": processed_count,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=max(len(cases) - processed_count, 0),
                diagnostics_json={
                    "selected_count": len(cases),
                    "result_statuses": [str(result["status"]) for result in results],
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="submitting")
            raise

    def _process_case(
        self,
        *,
        case: IssuanceCase,
        repository: UnderwritingRepository,
        adapters: dict[str, Any],
    ) -> dict[str, object]:
        carrier_code = self._resolve_carrier_code(case)
        if carrier_code is not None and case.carrier_code != carrier_code:
            repository.update_case(case, carrier_code=carrier_code)

        if not carrier_code:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
            return {
                "case_id": case.id,
                "status": "needs_human_review",
                "reason": "missing_carrier_code",
            }

        adapter = adapters.get(carrier_code)
        if adapter is None:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
            return {
                "case_id": case.id,
                "status": "needs_human_review",
                "reason": "unsupported_carrier",
                "carrier_code": carrier_code,
            }

        session_health = adapter.check_session()
        if session_health.status != "ready_for_bootstrap":
            return {
                "case_id": case.id,
                "status": "blocked",
                "carrier_code": carrier_code,
                "reason": "carrier_session_unavailable",
                "session_status": session_health.status,
                "missing_requirements": session_health.missing_requirements,
            }

        preparation = adapter.prepare_case(case)
        if preparation.status != "ready":
            if preparation.status == "missing_case_fields":
                repository.update_case(case, status=CaseStatus.COLLECTING_MATERIALS)
            return {
                "case_id": case.id,
                "status": "blocked",
                "carrier_code": carrier_code,
                "reason": "case_not_ready",
                "preparation_status": preparation.status,
                "missing_case_fields": preparation.missing_case_fields,
                "warnings": preparation.warnings,
            }

        repository.update_case(case, status=CaseStatus.UNDERWRITING_IN_PROGRESS)
        submission = adapter.submit_underwriting(case)
        if submission.status == "awaiting_payment":
            repository.update_case(case, status=CaseStatus.AWAITING_PAYMENT, payment_status="pending")
        elif submission.status == "submitted":
            repository.update_case(case, status=CaseStatus.UNDERWRITING_IN_PROGRESS)
        elif submission.status in {"blocked", "failed"}:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
        else:
            repository.update_case(case, status=CaseStatus.READY_FOR_UNDERWRITING)

        return {
            "case_id": case.id,
            "status": submission.status,
            "carrier_code": carrier_code,
            "summary": submission.summary,
        }

    @staticmethod
    def _resolve_carrier_code(case: IssuanceCase) -> str | None:
        if case.carrier_code:
            return case.carrier_code
        if case.insurance_product_line == "motorcycle":
            return "bpic_motor"
        return None
