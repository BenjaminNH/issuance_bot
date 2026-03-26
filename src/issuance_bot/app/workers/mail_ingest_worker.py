from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.app.workers.mail_worker import gmail_requirements, gmail_service
from issuance_bot.infra.settings import AppSettings, load_settings
from issuance_bot.services.mail_ingest import MailIngestService


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    requires = gmail_requirements(app_settings)
    configured = not requires
    status = "configured" if configured else "not_configured"
    return {
        "worker": "mail_ingest_worker",
        "status": status,
        "capabilities": {
            "name": "mail.ingest",
            "configured": configured,
            "details": (
                "Gmail mailbox polling and mail metadata persistence are available."
                if configured
                else "Gmail mailbox address, OAuth client secret, and token path are required."
            ),
            "requires": requires,
        },
    }


@dataclass(slots=True)
class MailIngestWorker:
    db_session: Any
    settings: AppSettings
    http_client: httpx.Client | None = None
    mailbox_service: Any | None = None
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, max_results: int = 25) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="mail_ingest_worker",
            worker_key="mail_ingest_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        requires = gmail_requirements(self.settings)
        if requires:
            summary = {
                "worker": "mail_ingest_worker",
                "status": "not_configured",
                "requires": requires,
            }
            heartbeat.mark_not_configured(diagnostics_json={"requires": requires})
            return summary

        heartbeat.mark_running(current_stage="polling")
        try:
            mailbox = self.mailbox_service or gmail_service(settings=self.settings, http_client=self.http_client)
            poll_result = mailbox.poll_once(max_results=max_results)
            ingest_service = MailIngestService(db_session=self.db_session)
            ingested = ingest_service.ingest_processed_messages(
                processed_message_ids=list(poll_result.get("processed_message_ids") or []),
                download_root=self.settings.resolved_mail_dir,
            )
            processed_count = sum(1 for item in ingested if item.status == "processed")
            summary = {
                "worker": "mail_ingest_worker",
                "status": "completed",
                "poll": poll_result,
                "ingest": [item.as_dict() for item in ingested],
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=max(len(ingested) - processed_count, 0),
                diagnostics_json={
                    "poll_processed_count": int(poll_result.get("processed_count") or 0),
                    "ingest_statuses": [item.status for item in ingested],
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="polling")
            raise
