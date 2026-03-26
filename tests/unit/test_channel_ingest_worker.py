from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker
from issuance_bot.domain.enums import MessageType, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


class _FakeAdapter:
    def __init__(self) -> None:
        self.clicked_sessions: list[str] = []
        self.last_n_calls: list[int] = []

    def scan_visible_sessions(self) -> dict[str, object]:
        return {
            "success": True,
            "sessions": [{"session_name": "testbot", "unread_count": 1, "has_unread": True}],
        }

    def click_session(self, session_name: str) -> dict[str, object]:
        self.clicked_sessions.append(session_name)
        return {"success": True}

    def get_messages(self, *, include_timestamps: bool = False, last_n: int | None = None) -> dict[str, object]:
        assert include_timestamps is False
        assert last_n is not None
        self.last_n_calls.append(last_n)
        return {
            "success": True,
            "messages": [
                {"type": "text", "title": "历史消息"},
                {"type": "text", "title": "新增消息"},
            ],
        }

    def find_image_items(self) -> dict[str, object]:
        return {"success": True, "images": []}


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_channel_ingest_worker_seeds_previous_window_from_db(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-existing",
                session_id="wechat_desktop:testbot",
                message_type=MessageType.TEXT,
                text_preview="历史消息",
                fingerprint="fp-existing",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "历史消息"},
            )
        )
        session.commit()

        worker = ChannelIngestWorker(
            adapter=_FakeAdapter(),
            db_session=session,
            session_name="testbot",
            max_last_n=20,
        )

        summary = worker.run_once()
        events = list(session.exec(select(InboundEvent).order_by(InboundEvent.id)))
        heartbeat = session.get(WorkerHeartbeat, "channel_ingest_worker:testbot")

    assert summary["status"] == "ingested"
    assert summary["worker_outcome"]["status"] == "messages_detected"
    assert summary["ingest"]["created_events"] == 1
    assert len(events) == 2
    assert sorted(event.text_preview for event in events) == ["历史消息", "新增消息"]
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.processed_count == 1
