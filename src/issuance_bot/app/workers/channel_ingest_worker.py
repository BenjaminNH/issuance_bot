from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.app.workers.channel_worker import ChannelWorker
from issuance_bot.services.channel_event_ingest import ChannelEventIngestService
from issuance_bot.services.channel_listener import ChannelListenerState


@dataclass(slots=True)
class ChannelIngestWorker:
    adapter: Any
    db_session: Session
    session_name: str
    max_last_n: int = 20
    state: ChannelListenerState = field(default_factory=ChannelListenerState)
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, scan_result: dict[str, object] | None = None) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="channel_ingest_worker",
            worker_key=f"channel_ingest_worker:{self.session_name}",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="polling")
        try:
            ingest_service = ChannelEventIngestService(self.db_session)
            if not self.state.previous_window(self.session_name):
                seeded_window = ingest_service.load_recent_window(
                    session_name=self.session_name,
                    limit=self.max_last_n,
                )
                if seeded_window:
                    self.state.mark_previous_window(self.session_name, seeded_window)

            worker = ChannelWorker(
                adapter=self.adapter,
                session_name=self.session_name,
                state=self.state,
                max_last_n=self.max_last_n,
            )
            outcome = worker.poll_once(scan_result=scan_result)
            outcome_payload = {
                "status": outcome.status,
                "session_name": outcome.session_name,
                "unread_count": outcome.unread_count,
                "window_size": outcome.window_size,
                "new_message_count": len(outcome.new_messages),
                "details": outcome.details,
            }
            ingest_summary = ingest_service.ingest_poll_outcome(outcome, media_adapter=self.adapter)
            summary = {
                "status": "ingested" if ingest_summary.status == "ingested" else outcome.status,
                "worker_outcome": outcome_payload,
                "ingest": ingest_summary.as_dict(),
            }
            heartbeat.mark_idle(
                processed_count=int(ingest_summary.created_events),
                backlog_count=max(int(outcome.unread_count or 0), 0),
                diagnostics_json={
                    "outcome_status": outcome.status,
                    "ingest_status": ingest_summary.status,
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(
                error_summary=str(exc),
                current_stage="polling",
                diagnostics_json={"session_name": self.session_name},
            )
            raise
