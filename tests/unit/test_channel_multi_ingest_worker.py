from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.app.workers.channel_multi_ingest_worker import ChannelMultiIngestWorker
from issuance_bot.infra.db.models import ChatSession, InboundEvent
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


class _FakeAdapter:
    def __init__(self) -> None:
        self.current_session: str | None = None
        self.scan_calls = 0
        self.messages_by_session = {
            "session-a": [
                {"type": "text", "title": "历史消息"},
                {"type": "text", "title": "新增消息"},
            ],
            "session-b": [
                {"type": "text", "title": "另一群历史消息"},
            ],
        }

    def scan_visible_sessions(self) -> dict[str, object]:
        self.scan_calls += 1
        return {
            "success": True,
            "sessions": [
                {"session_name": "session-a", "unread_count": 1, "has_unread": True},
                {"session_name": "session-b", "unread_count": 0, "has_unread": False},
            ],
        }

    def click_session(self, session_name: str) -> dict[str, object]:
        self.current_session = session_name
        return {"success": True}

    def get_messages(self, *, include_timestamps: bool = False, last_n: int | None = None) -> dict[str, object]:
        assert include_timestamps is False
        assert last_n is not None
        current = self.current_session
        assert current is not None
        return {"success": True, "messages": self.messages_by_session[current][-last_n:]}

    def find_image_items(self) -> dict[str, object]:
        return {"success": True, "images": []}


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_channel_multi_ingest_worker_processes_only_unread_sessions(tmp_path: Path) -> None:
    adapter = _FakeAdapter()
    with _build_session(tmp_path) as session:
        worker = ChannelMultiIngestWorker(
            adapter=adapter,
            db_session=session,
            session_names=["session-a", "session-b"],
            max_last_n=20,
            poll_seconds=1,
        )
        summary = worker.run_once()

        chat_sessions = list(session.exec(select(ChatSession)))
        inbound_events = list(session.exec(select(InboundEvent)))

    assert summary["status"] == "completed"
    assert summary["selected_session_count"] == 1
    assert summary["processed_events"] == 2
    assert adapter.scan_calls == 1
    assert len(chat_sessions) == 1
    assert chat_sessions[0].session_name == "session-a"
    assert len(inbound_events) == 2
    assert any(item.get("status") == "no_unread_skipped" for item in summary["sessions"])


def test_channel_multi_ingest_worker_run_loop_stops_by_max_cycles(tmp_path: Path) -> None:
    adapter = _FakeAdapter()
    with _build_session(tmp_path) as session:
        worker = ChannelMultiIngestWorker(
            adapter=adapter,
            db_session=session,
            session_names=["session-a"],
            max_last_n=20,
            poll_seconds=1,
        )
        summary = worker.run_loop(max_cycles=2, sleep_fn=lambda _: None)

    assert summary["status"] == "completed"
    assert summary["cycles"] == 2
    assert adapter.scan_calls == 2
