from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlmodel import Session

from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker
from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.infra.db.models import utc_now
from issuance_bot.services.channel_multi_listener import (
    FAILURE_STATUSES,
    MultiSessionPollPlanner,
    SessionRuntimeState,
    compute_backoff_seconds,
)


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ChannelMultiIngestWorker:
    adapter: Any
    db_session: Session
    session_names: list[str]
    max_last_n: int = 20
    max_sessions_per_cycle: int = 0
    probe_interval_seconds: int = 0
    poll_seconds: int = 10
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)
    runtime_states: dict[str, SessionRuntimeState] = field(init=False, repr=False)
    session_workers: dict[str, ChannelIngestWorker] = field(init=False, repr=False)
    planner: MultiSessionPollPlanner = field(init=False, repr=False)
    global_scan_errors: int = field(default=0, init=False, repr=False)
    global_backoff_until_monotonic: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        deduped_sessions: list[str] = []
        seen: set[str] = set()
        for item in self.session_names:
            session_name = str(item).strip()
            if not session_name or session_name in seen:
                continue
            seen.add(session_name)
            deduped_sessions.append(session_name)
        self.session_names = deduped_sessions

        self.runtime_states = {name: SessionRuntimeState() for name in self.session_names}
        self.session_workers = {
            name: ChannelIngestWorker(
                adapter=self.adapter,
                db_session=self.db_session,
                session_name=name,
                max_last_n=self.max_last_n,
                state=self.runtime_states[name].listener_state,
                heartbeat_host_name=self.heartbeat_host_name,
                heartbeat_run_id=self.heartbeat_run_id,
            )
            for name in self.session_names
        }
        self.planner = MultiSessionPollPlanner(
            max_sessions_per_cycle=self.max_sessions_per_cycle,
            probe_interval_seconds=self.probe_interval_seconds,
        )
        logger.info(
            "channel loop initialized sessions=%s poll_seconds=%s max_last_n=%s max_sessions_per_cycle=%s probe_interval_seconds=%s",
            self.session_names,
            self.poll_seconds,
            self.max_last_n,
            self.max_sessions_per_cycle,
            self.probe_interval_seconds,
        )

    def _global_heartbeat(self) -> WorkerHeartbeatRecorder:
        return WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="channel_ingest_worker",
            worker_key="channel_ingest_worker:__multi__",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )

    def run_once(
        self,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> dict[str, object]:
        heartbeat = self._global_heartbeat()
        now_monotonic = monotonic_fn()
        backlog_summary: dict[str, int] = {}
        heartbeat.mark_running(current_stage="scanning", diagnostics_json={"sessions": self.session_names})

        if now_monotonic < self.global_backoff_until_monotonic:
            remaining = max(int(self.global_backoff_until_monotonic - now_monotonic), 0)
            logger.warning("channel loop skipped by global backoff remaining_seconds=%s", remaining)
            summary = {
                "worker": "channel_multi_ingest_worker",
                "status": "global_backoff_skipped",
                "sessions": [],
                "skipped_session_count": len(self.session_names),
                "backoff_remaining_seconds": remaining,
            }
            heartbeat.mark_idle(
                processed_count=0,
                backlog_count=0,
                diagnostics_json={"status": "global_backoff_skipped", "remaining_seconds": remaining},
            )
            return summary

        scan_result = self.adapter.scan_visible_sessions()
        if not scan_result.get("success"):
            self.global_scan_errors += 1
            delay = compute_backoff_seconds(self.global_scan_errors)
            self.global_backoff_until_monotonic = now_monotonic + delay
            logger.error(
                "channel scan failed consecutive_errors=%s backoff_seconds=%s error=%s",
                self.global_scan_errors,
                delay,
                scan_result.get("error"),
            )
            heartbeat.mark_degraded(
                error_summary=str(scan_result.get("error")),
                current_stage="scanning",
                diagnostics_json={
                    "status": "scan_failed",
                    "consecutive_scan_errors": self.global_scan_errors,
                    "backoff_seconds": delay,
                },
            )
            return {
                "worker": "channel_multi_ingest_worker",
                "status": "scan_failed",
                "error": str(scan_result.get("error")),
                "consecutive_scan_errors": self.global_scan_errors,
                "backoff_seconds": delay,
            }

        self.global_scan_errors = 0
        self.global_backoff_until_monotonic = 0.0

        selected_sessions, session_index = self.planner.choose_sessions(
            monitored_sessions=self.session_names,
            scan_result=scan_result,
            runtime_states=self.runtime_states,
            now_monotonic=now_monotonic,
        )
        for session_name in self.session_names:
            backlog_summary[session_name] = int(session_index.get(session_name, {}).get("unread_count") or 0)
        logger.info(
            "channel cycle scan_ok monitored=%s selected=%s total_unread=%s",
            len(self.session_names),
            len(selected_sessions),
            sum(backlog_summary.values()),
        )

        session_summaries: list[dict[str, object]] = []
        total_created_events = 0
        total_unread = sum(backlog_summary.values())
        for session_name in selected_sessions:
            worker = self.session_workers[session_name]
            outcome = worker.run_once(scan_result=scan_result)
            session_summaries.append(outcome)

            ingest_payload = dict(outcome.get("ingest") or {})
            total_created_events += int(ingest_payload.get("created_events") or 0)

            runtime_state = self.runtime_states[session_name]
            worker_outcome = dict(outcome.get("worker_outcome") or {})
            outcome_status = str(worker_outcome.get("status") or "")
            runtime_state.last_outcome_status = outcome_status or None
            if outcome_status in FAILURE_STATUSES:
                runtime_state.consecutive_errors += 1
                runtime_state.backoff_until_monotonic = (
                    now_monotonic + compute_backoff_seconds(runtime_state.consecutive_errors)
                )
                logger.warning(
                    "session poll failed session=%s status=%s consecutive_errors=%s",
                    session_name,
                    outcome_status,
                    runtime_state.consecutive_errors,
                )
                continue

            runtime_state.consecutive_errors = 0
            runtime_state.backoff_until_monotonic = 0.0
            runtime_state.last_success_at = utc_now()
            logger.info(
                "session poll completed session=%s status=%s created_events=%s unread_count=%s",
                session_name,
                outcome_status,
                int(ingest_payload.get("created_events") or 0),
                int((dict(outcome.get('worker_outcome') or {})).get("unread_count") or 0),
            )
            if self.probe_interval_seconds > 0:
                runtime_state.next_probe_at_monotonic = now_monotonic + self.probe_interval_seconds

        for session_name in self.session_names:
            if session_name in selected_sessions:
                continue
            runtime_state = self.runtime_states[session_name]
            if runtime_state.backoff_until_monotonic > now_monotonic:
                session_summaries.append(
                    {
                        "status": "backoff_skipped",
                        "session_name": session_name,
                        "backoff_remaining_seconds": max(
                            int(runtime_state.backoff_until_monotonic - now_monotonic),
                            0,
                        ),
                    }
                )
            else:
                session_summaries.append(
                    {
                        "status": "no_unread_skipped",
                        "session_name": session_name,
                        "unread_count": backlog_summary.get(session_name, 0),
                    }
                )

        summary = {
            "worker": "channel_multi_ingest_worker",
            "status": "completed",
            "selected_session_count": len(selected_sessions),
            "processed_events": total_created_events,
            "total_unread": total_unread,
            "sessions": session_summaries,
        }
        logger.info(
            "channel cycle completed processed_events=%s selected=%s total_unread=%s",
            total_created_events,
            len(selected_sessions),
            total_unread,
        )
        heartbeat.mark_idle(
            processed_count=total_created_events,
            backlog_count=total_unread,
            diagnostics_json={
                "selected_session_count": len(selected_sessions),
                "session_names": selected_sessions,
                "session_unread": backlog_summary,
            },
        )
        return summary

    def run_loop(
        self,
        *,
        run_seconds: int = 0,
        max_cycles: int = 0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> dict[str, object]:
        started_at = monotonic_fn()
        cycles = 0
        total_processed_events = 0
        last_cycle: dict[str, object] | None = None
        logger.info("channel loop started run_seconds=%s max_cycles=%s", run_seconds, max_cycles)

        while True:
            last_cycle = self.run_once(monotonic_fn=monotonic_fn)
            cycles += 1
            total_processed_events += int(last_cycle.get("processed_events") or 0)
            logger.info(
                "channel loop heartbeat cycle=%s status=%s processed_events_total=%s",
                cycles,
                str(last_cycle.get("status")),
                total_processed_events,
            )

            elapsed_seconds = monotonic_fn() - started_at
            if run_seconds > 0 and elapsed_seconds >= run_seconds:
                logger.info("channel loop stopping because run_seconds reached elapsed=%.2f", elapsed_seconds)
                break
            if max_cycles > 0 and cycles >= max_cycles:
                logger.info("channel loop stopping because max_cycles reached cycles=%s", cycles)
                break

            sleep_fn(max(self.poll_seconds, 1))
        logger.info("channel loop completed cycles=%s processed_events=%s", cycles, total_processed_events)

        return {
            "worker": "channel_multi_ingest_worker",
            "status": "completed",
            "cycles": cycles,
            "processed_events": total_processed_events,
            "last_cycle": last_cycle or {},
        }
