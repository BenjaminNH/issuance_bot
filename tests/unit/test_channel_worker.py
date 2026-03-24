from __future__ import annotations

from issuance_bot.app.workers.channel_worker import ChannelWorker
from issuance_bot.services.channel_listener import ChannelListenerState


class _FakeAdapter:
    def __init__(self, *, sessions: list[dict], messages: list[dict]) -> None:
        self.sessions = sessions
        self.messages = messages
        self.clicked_sessions: list[str] = []
        self.last_n_calls: list[int] = []

    def scan_visible_sessions(self) -> dict[str, object]:
        return {"success": True, "sessions": self.sessions}

    def click_session(self, session_name: str) -> dict[str, object]:
        self.clicked_sessions.append(session_name)
        return {"success": True}

    def get_messages(self, *, include_timestamps: bool = False, last_n: int | None = None) -> dict[str, object]:
        assert include_timestamps is False
        assert last_n is not None
        self.last_n_calls.append(last_n)
        return {"success": True, "messages": self.messages[-last_n:]}


def test_channel_worker_reads_window_and_returns_new_messages() -> None:
    adapter = _FakeAdapter(
        sessions=[{"session_name": "testbot", "unread_count": 2, "has_unread": True}],
        messages=[
            {"type": "text", "title": "1"},
            {"type": "text", "title": "2"},
            {"type": "text", "title": "3"},
        ],
    )
    worker = ChannelWorker(adapter=adapter, session_name="testbot", state=ChannelListenerState(), max_last_n=20)

    outcome = worker.poll_once()

    assert outcome.status == "messages_detected"
    assert outcome.new_messages == adapter.messages
    assert adapter.clicked_sessions == ["testbot"]
    assert adapter.last_n_calls == [10]


def test_channel_worker_skips_when_same_stale_unread_count_repeats() -> None:
    adapter = _FakeAdapter(
        sessions=[{"session_name": "testbot", "unread_count": 3, "has_unread": True}],
        messages=[{"type": "text", "title": "1"}],
    )
    state = ChannelListenerState()
    state.mark_stale_unread("testbot", 3)
    worker = ChannelWorker(adapter=adapter, session_name="testbot", state=state, max_last_n=20)

    outcome = worker.poll_once()

    assert outcome.status == "stale_unread_skipped"
    assert adapter.clicked_sessions == []
    assert adapter.last_n_calls == []


def test_channel_worker_marks_stale_when_window_has_no_new_messages() -> None:
    adapter = _FakeAdapter(
        sessions=[{"session_name": "testbot", "unread_count": 2, "has_unread": True}],
        messages=[
            {"type": "text", "title": "1"},
            {"type": "text", "title": "2"},
            {"type": "text", "title": "3"},
        ],
    )
    state = ChannelListenerState()
    state.mark_previous_window("testbot", list(adapter.messages))
    worker = ChannelWorker(adapter=adapter, session_name="testbot", state=state, max_last_n=20)

    outcome = worker.poll_once()

    assert outcome.status == "stale_unread_detected"
    assert state.stale_unread("testbot") == 2


def test_channel_worker_clears_stale_when_unread_drops_to_zero() -> None:
    adapter = _FakeAdapter(
        sessions=[{"session_name": "testbot", "unread_count": 0, "has_unread": False}],
        messages=[],
    )
    state = ChannelListenerState()
    state.mark_stale_unread("testbot", 2)
    worker = ChannelWorker(adapter=adapter, session_name="testbot", state=state, max_last_n=20)

    outcome = worker.poll_once()

    assert outcome.status == "no_unread"
    assert state.stale_unread("testbot") is None
