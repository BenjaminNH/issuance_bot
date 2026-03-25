from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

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

    def run_once(self, *, max_results: int = 25) -> dict[str, object]:
        requires = gmail_requirements(self.settings)
        if requires:
            return {
                "worker": "mail_ingest_worker",
                "status": "not_configured",
                "requires": requires,
            }

        mailbox = self.mailbox_service or gmail_service(settings=self.settings, http_client=self.http_client)
        poll_result = mailbox.poll_once(max_results=max_results)
        ingest_service = MailIngestService(db_session=self.db_session)
        ingested = ingest_service.ingest_processed_messages(
            processed_message_ids=list(poll_result.get("processed_message_ids") or []),
            download_root=self.settings.resolved_mail_dir,
        )
        return {
            "worker": "mail_ingest_worker",
            "status": "completed",
            "poll": poll_result,
            "ingest": [item.as_dict() for item in ingested],
        }
