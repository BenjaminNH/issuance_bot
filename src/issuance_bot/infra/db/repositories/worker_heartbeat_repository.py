from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session

from issuance_bot.infra.db.models import WorkerHeartbeat, utc_now


@dataclass(slots=True)
class WorkerHeartbeatRepository:
    db_session: Session

    def get(self, worker_key: str) -> WorkerHeartbeat | None:
        return self.db_session.get(WorkerHeartbeat, worker_key)

    def upsert_heartbeat(
        self,
        *,
        worker_key: str,
        worker_type: str,
        host_name: str,
        run_id: str,
        status: str,
        current_stage: str | None = None,
        current_object_id: str | None = None,
        last_success_at: datetime | None = None,
        last_error_at: datetime | None = None,
        last_error_summary: str | None = None,
        backlog_count: int | None = None,
        processed_count: int | None = None,
        diagnostics_json: dict[str, Any] | None = None,
    ) -> WorkerHeartbeat:
        now = utc_now()
        heartbeat = self.db_session.get(WorkerHeartbeat, worker_key)
        if heartbeat is None:
            heartbeat = WorkerHeartbeat(
                worker_key=worker_key,
                worker_type=worker_type,
                host_name=host_name,
                run_id=run_id,
                status=status,
                current_stage=current_stage,
                current_object_id=current_object_id,
                last_seen_at=now,
                last_success_at=last_success_at,
                last_error_at=last_error_at,
                last_error_summary=last_error_summary,
                backlog_count=backlog_count or 0,
                processed_count=processed_count or 0,
                diagnostics_json=dict(diagnostics_json) if diagnostics_json is not None else None,
                created_at=now,
                updated_at=now,
            )
        else:
            heartbeat.worker_type = worker_type
            heartbeat.host_name = host_name
            heartbeat.run_id = run_id
            heartbeat.status = status
            heartbeat.last_seen_at = now
            heartbeat.updated_at = now
            if current_stage is not None:
                heartbeat.current_stage = current_stage
            if current_object_id is not None:
                heartbeat.current_object_id = current_object_id
            if last_success_at is not None:
                heartbeat.last_success_at = last_success_at
            if last_error_at is not None:
                heartbeat.last_error_at = last_error_at
            if last_error_summary is not None:
                heartbeat.last_error_summary = last_error_summary
            if backlog_count is not None:
                heartbeat.backlog_count = backlog_count
            if processed_count is not None:
                heartbeat.processed_count = processed_count
            if diagnostics_json is not None:
                heartbeat.diagnostics_json = dict(diagnostics_json)
        self.db_session.add(heartbeat)
        return heartbeat
