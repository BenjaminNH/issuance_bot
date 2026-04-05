from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from issuance_bot.infra.settings import AppSettings, load_settings
from issuance_bot.services.channel_listener import ChannelListenerState, compute_new_messages, compute_window_size


class ChannelAdapterProtocol(Protocol):
    def scan_visible_sessions(self) -> dict[str, Any]: ...
    def click_session(self, session_name: str) -> dict[str, Any]: ...
    def get_messages(self, *, include_timestamps: bool = False, last_n: int | None = None) -> dict[str, Any]: ...


@dataclass(slots=True)
class ChannelWorkerOutcome:
    status: str
    session_name: str
    unread_count: int
    window_size: int
    new_messages: list[dict[str, Any]]
    current_messages: list[dict[str, Any]]
    details: str | None = None


@dataclass(slots=True)
class ChannelWorker:
    adapter: ChannelAdapterProtocol
    session_name: str
    state: ChannelListenerState
    max_last_n: int = 20

    def _poll_from_scan_result(self, *, scan_result: dict[str, Any]) -> ChannelWorkerOutcome:
        if not scan_result.get("success"):
            return ChannelWorkerOutcome(
                status="scan_failed",
                session_name=self.session_name,
                unread_count=0,
                window_size=0,
                new_messages=[],
                current_messages=[],
                details=str(scan_result.get("error")),
            )

        session = next(
            (item for item in scan_result.get("sessions", []) if item.get("session_name") == self.session_name),
            None,
        )
        if session is None:
            return ChannelWorkerOutcome(
                status="session_not_visible",
                session_name=self.session_name,
                unread_count=0,
                window_size=0,
                new_messages=[],
                current_messages=[],
                details=f"Session '{self.session_name}' is not visible.",
            )

        unread_count = int(session.get("unread_count", 0))
        if unread_count <= 0:
            self.state.clear_stale_unread(self.session_name)
            return ChannelWorkerOutcome(
                status="no_unread",
                session_name=self.session_name,
                unread_count=0,
                window_size=0,
                new_messages=[],
                current_messages=[],
            )

        if self.state.stale_unread(self.session_name) == unread_count:
            return ChannelWorkerOutcome(
                status="stale_unread_skipped",
                session_name=self.session_name,
                unread_count=unread_count,
                window_size=0,
                new_messages=[],
                current_messages=[],
            )

        click_result = self.adapter.click_session(self.session_name)
        if not click_result.get("success"):
            return ChannelWorkerOutcome(
                status="click_failed",
                session_name=self.session_name,
                unread_count=unread_count,
                window_size=0,
                new_messages=[],
                current_messages=[],
                details=str(click_result.get("error")),
            )

        window_size = compute_window_size(unread_count=unread_count, max_last_n=self.max_last_n)
        messages_result = self.adapter.get_messages(include_timestamps=False, last_n=window_size)
        if not messages_result.get("success"):
            return ChannelWorkerOutcome(
                status="read_failed",
                session_name=self.session_name,
                unread_count=unread_count,
                window_size=window_size,
                new_messages=[],
                current_messages=[],
                details=str(messages_result.get("error")),
            )

        current_messages = list(messages_result.get("messages", []))
        previous_messages = self.state.previous_window(self.session_name)
        new_messages = compute_new_messages(previous_messages, current_messages)
        self.state.mark_previous_window(self.session_name, current_messages)

        if new_messages:
            self.state.clear_stale_unread(self.session_name)
            return ChannelWorkerOutcome(
                status="messages_detected",
                session_name=self.session_name,
                unread_count=unread_count,
                window_size=window_size,
                new_messages=new_messages,
                current_messages=current_messages,
            )

        self.state.mark_stale_unread(self.session_name, unread_count)
        return ChannelWorkerOutcome(
            status="stale_unread_detected",
            session_name=self.session_name,
            unread_count=unread_count,
            window_size=window_size,
            new_messages=[],
            current_messages=current_messages,
        )

    def poll_once(self, *, scan_result: dict[str, Any] | None = None) -> ChannelWorkerOutcome:
        resolved_scan_result = scan_result if scan_result is not None else self.adapter.scan_visible_sessions()
        return self._poll_from_scan_result(scan_result=resolved_scan_result)


def worker_summary(
    *,
    settings: AppSettings | None = None,
    session_name: str | None = None,
    max_last_n: int = 20,
) -> dict[str, object]:
    app_settings = settings or load_settings()
    return {
        "worker": "channel_worker",
        "status": "configured",
        "capabilities": {
            "name": "channel.wechat_listener",
            "configured": True,
            "status": "configured",
            "details": "Unread-driven WeChat listener worker with overlap-window diffing.",
            "wechat_window_title": app_settings.wechat_window_title,
            "wechat_poll_seconds": app_settings.wechat_poll_seconds,
            "wechat_download_dir": str(app_settings.resolved_wechat_download_dir),
            "wechat_screenshot_dir": str(app_settings.resolved_wechat_screenshot_dir),
            "session_name": session_name,
            "max_last_n": max_last_n,
        },
    }
