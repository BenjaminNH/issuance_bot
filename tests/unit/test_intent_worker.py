from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.app.workers.intent_worker import IntentWorker
from issuance_bot.domain.enums import OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, MediaAsset, OcrResult, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_intent_worker_processes_pending_sessions(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        worker = IntentWorker(db_session=session)
        summary = worker.run_once(limit_sessions=10, window_size=20)
        heartbeat = session.get(WorkerHeartbeat, "intent_worker")

    assert summary["status"] == "completed"
    assert summary["selected_count"] == 1
    assert summary["results"][0]["intent"] == "new_issuance_request"
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.processed_count == 1
    assert heartbeat.backlog_count == 0
