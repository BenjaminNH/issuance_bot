from __future__ import annotations

import json
from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.app.workers.mail_ingest_worker import MailIngestWorker
from issuance_bot.domain.enums import ProcessingStatus
from issuance_bot.infra.db.models import MailAttachment, MailMessage, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.mail_ingest import MailIngestService


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def _write_downloaded_message(root: Path, *, message_id: str) -> None:
    message_dir = root / message_id
    attachments_dir = message_dir / "attachments"
    attachments_dir.mkdir(parents=True, exist_ok=True)
    attachment_path = attachments_dir / "policy.pdf"
    attachment_path.write_bytes(b"%PDF-1.4")
    (message_dir / "body.txt").write_text("policy body", encoding="utf-8")
    (message_dir / "message.json").write_text(
        json.dumps(
            {
                "id": message_id,
                "thread_id": "thread-1",
                "internal_date": "1710000000000",
                "subject": "保单邮件",
                "from": "carrier@example.com",
                "to": "bot@example.com",
                "snippet": "请查收保单",
                "attachments": [
                    {
                        "filename": "policy.pdf",
                        "mime_type": "application/pdf",
                        "size": len(b"%PDF-1.4"),
                        "path": str(attachment_path),
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


class _FakeMailbox:
    def __init__(self, download_root: Path) -> None:
        self.download_root = download_root

    def poll_once(self, *, max_results: int = 25) -> dict[str, object]:
        _write_downloaded_message(self.download_root, message_id="msg-1")
        return {
            "processed_count": 1,
            "downloaded_attachment_count": 1,
            "processed_message_ids": ["msg-1"],
            "download_root": str(self.download_root),
            "query": "in:anywhere newer_than:7d",
        }


def test_mail_ingest_service_persists_message_and_attachments(tmp_path: Path) -> None:
    download_root = tmp_path / "var" / "mail"
    _write_downloaded_message(download_root, message_id="msg-1")

    with _build_session(tmp_path) as session:
        service = MailIngestService(db_session=session)
        summaries = service.ingest_processed_messages(
            processed_message_ids=["msg-1"],
            download_root=download_root,
        )
        messages = list(session.exec(select(MailMessage)))
        attachments = list(session.exec(select(MailAttachment)))

    assert summaries[0].status == "processed"
    assert len(messages) == 1
    assert messages[0].subject == "保单邮件"
    assert messages[0].processed_status == ProcessingStatus.COMPLETED
    assert messages[0].attachment_count == 1
    assert len(attachments) == 1
    assert attachments[0].filename == "policy.pdf"


def test_mail_ingest_service_skips_existing_message(tmp_path: Path) -> None:
    download_root = tmp_path / "var" / "mail"
    _write_downloaded_message(download_root, message_id="msg-1")

    with _build_session(tmp_path) as session:
        service = MailIngestService(db_session=session)
        first = service.ingest_processed_messages(processed_message_ids=["msg-1"], download_root=download_root)
        second = service.ingest_processed_messages(processed_message_ids=["msg-1"], download_root=download_root)

    assert first[0].status == "processed"
    assert second[0].status == "skipped"


def test_mail_ingest_worker_polls_and_persists(tmp_path: Path) -> None:
    settings = AppSettings(
        app_data_dir=tmp_path / "var",
        gmail_mailbox_address="bot@example.com",
        gmail_client_secret_path=tmp_path / "client-secret.json",
        gmail_token_path=tmp_path / "gmail-token.json",
    )
    settings.ensure_runtime_directories()
    settings.gmail_client_secret_path.write_text("{}", encoding="utf-8")
    settings.gmail_token_path.write_text("{}", encoding="utf-8")

    engine = create_engine_for_settings(settings)
    init_db(engine)

    with Session(engine) as session:
        worker = MailIngestWorker(
            db_session=session,
            settings=settings,
            mailbox_service=_FakeMailbox(settings.resolved_mail_dir),
        )
        summary = worker.run_once(max_results=10)

        messages = list(session.exec(select(MailMessage)))
        heartbeat = session.get(WorkerHeartbeat, "mail_ingest_worker")

    assert summary["status"] == "completed"
    assert summary["poll"]["processed_count"] == 1
    assert summary["ingest"][0]["status"] == "processed"
    assert len(messages) == 1
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.processed_count == 1
