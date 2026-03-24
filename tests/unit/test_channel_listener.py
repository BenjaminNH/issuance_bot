from __future__ import annotations

from issuance_bot.services.channel_listener import (
    ChannelListenerState,
    compute_new_messages,
    compute_window_size,
)


def test_compute_window_size_uses_overlap_and_min_window() -> None:
    assert compute_window_size(unread_count=1, max_last_n=20) == 10
    assert compute_window_size(unread_count=3, max_last_n=20) == 10
    assert compute_window_size(unread_count=8, max_last_n=20) == 13
    assert compute_window_size(unread_count=30, max_last_n=20) == 20


def test_compute_new_messages_uses_suffix_prefix_overlap() -> None:
    previous = [
        {"type": "text", "title": "1"},
        {"type": "text", "title": "2"},
        {"type": "text", "title": "3"},
    ]
    current = [
        {"type": "text", "title": "3"},
        {"type": "text", "title": "4"},
        {"type": "text", "title": "5"},
        {"type": "text", "title": "动画表情"},
    ]

    new_messages = compute_new_messages(previous, current)

    assert new_messages == [
        {"type": "text", "title": "4"},
        {"type": "text", "title": "5"},
        {"type": "text", "title": "动画表情"},
    ]


def test_listener_state_tracks_previous_windows_and_stale_unread() -> None:
    state = ChannelListenerState()

    state.mark_previous_window(
        "testbot",
        [{"type": "text", "title": "1"}],
    )
    state.mark_stale_unread("testbot", 3)

    assert state.previous_window("testbot") == [{"type": "text", "title": "1"}]
    assert state.stale_unread("testbot") == 3

    state.clear_stale_unread("testbot")

    assert state.stale_unread("testbot") is None
