from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_OVERLAP = 5
DEFAULT_MIN_WINDOW = 10


def render_message(message: dict[str, Any]) -> str:
    return f"{message['type']}|{message['title']}"


def compute_new_messages(
    previous_messages: list[dict[str, Any]],
    current_messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    previous_rendered = [render_message(message) for message in previous_messages]
    current_rendered = [render_message(message) for message in current_messages]

    max_overlap = min(len(previous_rendered), len(current_rendered))
    overlap = 0
    for size in range(max_overlap, 0, -1):
        if previous_rendered[-size:] == current_rendered[:size]:
            overlap = size
            break

    return current_messages[overlap:]


def compute_window_size(
    *,
    unread_count: int,
    max_last_n: int,
    overlap: int = DEFAULT_OVERLAP,
    min_window: int = DEFAULT_MIN_WINDOW,
) -> int:
    return min(max(unread_count + overlap, min_window), max_last_n)


@dataclass(slots=True)
class ChannelListenerState:
    previous_windows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    stale_unread_ack: dict[str, int] = field(default_factory=dict)

    def previous_window(self, session_name: str) -> list[dict[str, Any]]:
        return list(self.previous_windows.get(session_name, []))

    def mark_previous_window(self, session_name: str, messages: list[dict[str, Any]]) -> None:
        self.previous_windows[session_name] = list(messages)

    def stale_unread(self, session_name: str) -> int | None:
        return self.stale_unread_ack.get(session_name)

    def mark_stale_unread(self, session_name: str, unread_count: int) -> None:
        self.stale_unread_ack[session_name] = unread_count

    def clear_stale_unread(self, session_name: str) -> None:
        self.stale_unread_ack.pop(session_name, None)
