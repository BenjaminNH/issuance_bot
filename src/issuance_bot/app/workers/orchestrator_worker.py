from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import func
from sqlmodel import Session, select

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.app.workers.intent_worker import IntentWorker, build_llm_evaluator, llm_requirements
from issuance_bot.app.workers.mail_ingest_worker import MailIngestWorker
from issuance_bot.app.workers.ocr_worker import OcrWorker, build_ocr_provider, ocr_requirements
from issuance_bot.app.workers.underwriting_worker import (
    MAIL_POLL_STATE_KEY,
    UnderwritingWorker,
    build_carrier_adapters,
)
from issuance_bot.app.workers.wechat_outbound_worker import WeChatOutboundWorker
from issuance_bot.domain.enums import CaseStatus, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, MediaAsset, OutboundMessage
from issuance_bot.infra.settings import AppSettings, load_settings


MAIL_ALWAYS_ACTIVE_CASE_STATUSES = {
    CaseStatus.AWAITING_POLICY_EMAIL,
    CaseStatus.POLICY_UNPACKING,
    CaseStatus.DELIVERING_POLICY,
}
MAIL_POLL_INTERVAL_1_SECONDS = 60
MAIL_POLL_INTERVAL_2_SECONDS = 45
MAIL_POLL_INTERVAL_3_SECONDS = 30
MAIL_POLL_STAGE_1_CUTOFF_SECONDS = 10 * 60
MAIL_POLL_STAGE_2_CUTOFF_SECONDS = 20 * 60


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _progressive_mail_interval_seconds(*, elapsed_since_payment_qr_seconds: float) -> int:
    if elapsed_since_payment_qr_seconds < MAIL_POLL_STAGE_1_CUTOFF_SECONDS:
        return MAIL_POLL_INTERVAL_1_SECONDS
    if elapsed_since_payment_qr_seconds < MAIL_POLL_STAGE_2_CUTOFF_SECONDS:
        return MAIL_POLL_INTERVAL_2_SECONDS
    return MAIL_POLL_INTERVAL_3_SECONDS


def _case_mail_poll_state(case: IssuanceCase) -> dict[str, Any]:
    if isinstance(case.mail_poll_strategy_json, dict) and case.mail_poll_strategy_json:
        return dict(case.mail_poll_strategy_json)
    extracted_fields = dict(case.extracted_fields_json or {})
    raw_state = extracted_fields.get(MAIL_POLL_STATE_KEY)
    return dict(raw_state) if isinstance(raw_state, dict) else {}


def _case_is_due_for_mail_poll(case: IssuanceCase, *, now: datetime) -> bool:
    if case.status in MAIL_ALWAYS_ACTIVE_CASE_STATUSES:
        return True
    if case.status != CaseStatus.PAYMENT_QR_SENT:
        return False
    next_mail_poll_at = _coerce_utc_datetime(case.next_mail_poll_at)
    if next_mail_poll_at is not None:
        return next_mail_poll_at <= now
    state = _case_mail_poll_state(case)
    next_mail_poll_at = _parse_iso_datetime(str(state.get("next_mail_poll_at") or ""))
    if next_mail_poll_at is None:
        return True
    return next_mail_poll_at <= now


def _advance_case_mail_poll_state(case: IssuanceCase, *, now: datetime) -> None:
    state = _case_mail_poll_state(case)
    payment_qr_sent_at = _coerce_utc_datetime(case.payment_qr_sent_at) or _parse_iso_datetime(
        str(state.get("payment_qr_sent_at") or "")
    )
    if payment_qr_sent_at is None:
        payment_qr_sent_at = now
    elapsed_seconds = max((now - payment_qr_sent_at).total_seconds(), 0.0)
    next_interval = _progressive_mail_interval_seconds(elapsed_since_payment_qr_seconds=elapsed_seconds)
    next_mail_poll_at = now + timedelta(seconds=next_interval)
    phase = (
        "progressive_60s"
        if next_interval == MAIL_POLL_INTERVAL_1_SECONDS
        else ("progressive_45s" if next_interval == MAIL_POLL_INTERVAL_2_SECONDS else "progressive_30s")
    )
    next_state = {
        "mode": "progressive_after_payment_qr",
        "payment_qr_sent_at": payment_qr_sent_at.isoformat(),
        "last_polled_at": now.isoformat(),
        "next_mail_poll_at": next_mail_poll_at.isoformat(),
        "current_interval_seconds": next_interval,
        "phase": phase,
    }
    case.payment_qr_sent_at = payment_qr_sent_at
    case.next_mail_poll_at = next_mail_poll_at
    case.mail_poll_strategy_json = next_state
    extracted_fields = dict(case.extracted_fields_json or {})
    extracted_fields[MAIL_POLL_STATE_KEY] = next_state
    case.extracted_fields_json = extracted_fields


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    return {
        "worker": "orchestrator_worker",
        "status": "configured",
        "capabilities": {
            "name": "orchestrator.worker",
            "configured": True,
            "details": (
                "Conditional orchestrator that runs OCR, intent, mail, and underwriting only when queue or case state"
                " indicates work is needed."
            ),
            "wechat_poll_seconds": app_settings.wechat_poll_seconds,
        },
    }


@dataclass(slots=True)
class OrchestratorWorker:
    db_session: Session
    settings: AppSettings | None = None
    allow_rule_fallback_on_llm_error: bool = False
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)
    ocr_worker: OcrWorker | None = field(default=None, init=False, repr=False)
    intent_worker: IntentWorker = field(init=False, repr=False)
    mail_worker: MailIngestWorker = field(init=False, repr=False)
    underwriting_worker: UnderwritingWorker = field(init=False, repr=False)
    wechat_outbound_worker: WeChatOutboundWorker = field(init=False, repr=False)

    def __post_init__(self) -> None:
        app_settings = self.settings or load_settings()
        llm_evaluator = None
        if not llm_requirements(app_settings):
            llm_evaluator = build_llm_evaluator(app_settings)
        if not ocr_requirements(app_settings):
            self.ocr_worker = OcrWorker(
                db_session=self.db_session,
                provider=build_ocr_provider(app_settings),
                raw_result_dir=app_settings.resolved_ocr_result_dir,
                heartbeat_host_name=self.heartbeat_host_name,
                heartbeat_run_id=self.heartbeat_run_id,
            )
        self.intent_worker = IntentWorker(
            db_session=self.db_session,
            settings=app_settings,
            llm_evaluator=llm_evaluator,
            allow_rule_fallback_on_llm_error=self.allow_rule_fallback_on_llm_error,
            heartbeat_host_name=self.heartbeat_host_name,
            heartbeat_run_id=self.heartbeat_run_id,
        )
        self.mail_worker = MailIngestWorker(
            db_session=self.db_session,
            settings=app_settings,
            heartbeat_host_name=self.heartbeat_host_name,
            heartbeat_run_id=self.heartbeat_run_id,
        )
        self.underwriting_worker = UnderwritingWorker(
            db_session=self.db_session,
            settings=app_settings,
            carrier_adapters=build_carrier_adapters(app_settings),
            heartbeat_host_name=self.heartbeat_host_name,
            heartbeat_run_id=self.heartbeat_run_id,
        )
        self.wechat_outbound_worker = WeChatOutboundWorker(
            db_session=self.db_session,
            settings=app_settings,
            heartbeat_host_name=self.heartbeat_host_name,
            heartbeat_run_id=self.heartbeat_run_id,
        )

    def _heartbeat(self) -> WorkerHeartbeatRecorder:
        return WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="orchestrator_worker",
            worker_key="orchestrator_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )

    def _pending_media_count(self) -> int:
        statement = select(func.count(MediaAsset.id)).where(MediaAsset.ocr_status == OcrStatus.PENDING)
        return int(self.db_session.exec(statement).one())

    def _pending_event_count(self) -> int:
        statement = select(func.count(InboundEvent.id)).where(InboundEvent.processed_status == ProcessingStatus.PENDING)
        return int(self.db_session.exec(statement).one())

    def _ready_underwriting_count(self) -> int:
        statement = select(func.count(IssuanceCase.id)).where(IssuanceCase.status == CaseStatus.READY_FOR_UNDERWRITING)
        return int(self.db_session.exec(statement).one())

    def _pending_outbound_count(self) -> int:
        statement = select(func.count(OutboundMessage.id)).where(
            OutboundMessage.send_status == "pending",
            OutboundMessage.channel == "wechat_desktop",
        )
        return int(self.db_session.exec(statement).one())

    def _mail_due_cases(self, *, now: datetime | None = None) -> list[IssuanceCase]:
        current = now or datetime.now(timezone.utc)
        statement = select(IssuanceCase).where(
            IssuanceCase.status.in_(tuple(MAIL_ALWAYS_ACTIVE_CASE_STATUSES | {CaseStatus.PAYMENT_QR_SENT}))
        )
        cases = list(self.db_session.exec(statement))
        return [case for case in cases if _case_is_due_for_mail_poll(case, now=current)]

    def _mail_active_case_count(self) -> int:
        return len(self._mail_due_cases())

    def _snapshot(self) -> dict[str, int]:
        return {
            "pending_media_count": self._pending_media_count(),
            "pending_event_count": self._pending_event_count(),
            "ready_underwriting_count": self._ready_underwriting_count(),
            "pending_outbound_count": self._pending_outbound_count(),
            "mail_active_case_count": self._mail_active_case_count(),
        }

    def run_once(
        self,
        *,
        ocr_limit: int,
        limit_sessions: int,
        window_size: int,
        mail_max_results: int,
        limit_cases: int,
    ) -> dict[str, object]:
        heartbeat = self._heartbeat()
        heartbeat.mark_running(current_stage="planning")
        try:
            before = self._snapshot()
            triggered_jobs: list[str] = []
            results: dict[str, dict[str, Any]] = {}

            if before["pending_media_count"] > 0 and self.ocr_worker is not None:
                triggered_jobs.append("ocr")
                results["ocr"] = self.ocr_worker.run_once(limit=ocr_limit)
            else:
                results["ocr"] = {
                    "worker": "ocr_worker",
                    "status": "skipped",
                    "reason": "no_pending_media" if before["pending_media_count"] <= 0 else "not_configured",
                }

            if before["pending_event_count"] > 0:
                triggered_jobs.append("intent")
                results["intent"] = self.intent_worker.run_once(limit_sessions=limit_sessions, window_size=window_size)
            else:
                results["intent"] = {
                    "worker": "intent_worker",
                    "status": "skipped",
                    "reason": "no_pending_events",
                }

            ready_underwriting_count = self._ready_underwriting_count()
            if ready_underwriting_count > 0:
                triggered_jobs.append("underwriting")
                results["underwriting"] = self.underwriting_worker.run_once(limit_cases=limit_cases)
            else:
                results["underwriting"] = {
                    "worker": "underwriting_worker",
                    "status": "skipped",
                    "reason": "no_ready_cases",
                }

            pending_event_count = self._pending_event_count()
            pending_outbound_count = self._pending_outbound_count()
            if pending_outbound_count > 0 and pending_event_count == 0:
                triggered_jobs.append("wechat_outbound")
                results["wechat_outbound"] = self.wechat_outbound_worker.run_once(limit_messages=pending_outbound_count)
            else:
                results["wechat_outbound"] = {
                    "worker": "wechat_outbound_worker",
                    "status": "skipped",
                    "reason": "pending_events_present" if pending_event_count > 0 else "no_pending_outbound",
                }

            due_mail_cases = self._mail_due_cases()
            if due_mail_cases:
                triggered_jobs.append("mail")
                results["mail"] = self.mail_worker.run_once(max_results=mail_max_results)
                poll_completed_at = datetime.now(timezone.utc)
                for case in due_mail_cases:
                    _advance_case_mail_poll_state(case, now=poll_completed_at)
                    self.db_session.add(case)
            else:
                results["mail"] = {
                    "worker": "mail_ingest_worker",
                    "status": "skipped",
                    "reason": "no_due_mail_cases",
                }

            after = self._snapshot()
            has_activity = bool(triggered_jobs)
            processed_count = int(results.get("ocr", {}).get("processed_count") or 0) + int(
                results.get("intent", {}).get("processed_count") or 0
            ) + int(results.get("mail", {}).get("poll", {}).get("processed_count") or 0) + int(
                results.get("underwriting", {}).get("processed_count") or 0
            ) + int(
                results.get("wechat_outbound", {}).get("sent_count") or 0
            )
            summary = {
                "worker": "orchestrator_worker",
                "status": "completed",
                "has_activity": has_activity,
                "triggered_jobs": triggered_jobs,
                "snapshot_before": before,
                "snapshot_after": after,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=before["pending_media_count"] + before["pending_event_count"],
                diagnostics_json={
                    "has_activity": has_activity,
                    "triggered_jobs": triggered_jobs,
                    "snapshot_before": before,
                    "snapshot_after": after,
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="running")
            raise

    def run_loop(
        self,
        *,
        ocr_limit: int,
        limit_sessions: int,
        window_size: int,
        mail_max_results: int,
        limit_cases: int,
        idle_sleep_seconds: int,
        active_sleep_seconds: int,
        run_seconds: int = 0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> dict[str, object]:
        started_at = monotonic_fn()
        cycles = 0
        active_cycles = 0
        last_cycle: dict[str, object] | None = None

        while True:
            last_cycle = self.run_once(
                ocr_limit=ocr_limit,
                limit_sessions=limit_sessions,
                window_size=window_size,
                mail_max_results=mail_max_results,
                limit_cases=limit_cases,
            )
            cycles += 1
            if bool(last_cycle.get("has_activity")):
                active_cycles += 1
                sleep_seconds = max(active_sleep_seconds, 1)
            else:
                sleep_seconds = max(idle_sleep_seconds, 1)

            elapsed_seconds = monotonic_fn() - started_at
            if run_seconds > 0 and elapsed_seconds >= run_seconds:
                break

            sleep_fn(sleep_seconds)

        return {
            "worker": "orchestrator_worker",
            "status": "completed",
            "cycles": cycles,
            "active_cycles": active_cycles,
            "last_cycle": last_cycle or {},
        }
