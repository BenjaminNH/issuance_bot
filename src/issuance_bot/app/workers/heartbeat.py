from __future__ import annotations

from dataclasses import dataclass, field
from socket import gethostname
from typing import Any
from uuid import uuid4

from sqlmodel import Session

from issuance_bot.infra.db.models import utc_now
from issuance_bot.infra.db.repositories import WorkerHeartbeatRepository


def default_worker_host_name() -> str:
    return gethostname() or "unknown-host"


def default_worker_run_id() -> str:
    return uuid4().hex


@dataclass(slots=True)
class WorkerHeartbeatRecorder:
    db_session: Session
    worker_type: str
    worker_key: str
    host_name: str = field(default_factory=default_worker_host_name)
    run_id: str = field(default_factory=default_worker_run_id)
    repository: WorkerHeartbeatRepository = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.repository = WorkerHeartbeatRepository(self.db_session)

    def mark_running(
        self,
        *,
        current_stage: str,
        current_object_id: str | None = None,
        backlog_count: int | None = None,
        diagnostics_json: dict[str, Any] | None = None,
    ) -> None:
        self.repository.upsert_heartbeat(
            worker_key=self.worker_key,
            worker_type=self.worker_type,
            host_name=self.host_name,
            run_id=self.run_id,
            status="running",
            current_stage=current_stage,
            current_object_id=current_object_id,
            backlog_count=backlog_count,
            diagnostics_json=diagnostics_json,
        )
        self.db_session.commit()

    def mark_idle(
        self,
        *,
        processed_count: int,
        backlog_count: int = 0,
        current_stage: str = "idle",
        diagnostics_json: dict[str, Any] | None = None,
    ) -> None:
        self.repository.upsert_heartbeat(
            worker_key=self.worker_key,
            worker_type=self.worker_type,
            host_name=self.host_name,
            run_id=self.run_id,
            status="idle",
            current_stage=current_stage,
            last_success_at=utc_now(),
            backlog_count=backlog_count,
            processed_count=processed_count,
            diagnostics_json=diagnostics_json,
        )
        self.db_session.commit()

    def mark_not_configured(
        self,
        *,
        diagnostics_json: dict[str, Any] | None = None,
    ) -> None:
        self.repository.upsert_heartbeat(
            worker_key=self.worker_key,
            worker_type=self.worker_type,
            host_name=self.host_name,
            run_id=self.run_id,
            status="not_configured",
            current_stage="idle",
            diagnostics_json=diagnostics_json,
        )
        self.db_session.commit()

    def mark_degraded(
        self,
        *,
        error_summary: str,
        current_stage: str,
        current_object_id: str | None = None,
        backlog_count: int | None = None,
        diagnostics_json: dict[str, Any] | None = None,
    ) -> None:
        self.repository.upsert_heartbeat(
            worker_key=self.worker_key,
            worker_type=self.worker_type,
            host_name=self.host_name,
            run_id=self.run_id,
            status="degraded",
            current_stage=current_stage,
            current_object_id=current_object_id,
            last_error_at=utc_now(),
            last_error_summary=error_summary,
            backlog_count=backlog_count,
            diagnostics_json=diagnostics_json,
        )
        self.db_session.commit()
