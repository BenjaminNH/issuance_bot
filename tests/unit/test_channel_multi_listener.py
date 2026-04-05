from __future__ import annotations

from issuance_bot.services.channel_multi_listener import (
    MultiSessionPollPlanner,
    SessionRuntimeState,
    compute_backoff_seconds,
)


def test_compute_backoff_seconds_uses_ladder() -> None:
    assert compute_backoff_seconds(0) == 0
    assert compute_backoff_seconds(1) == 2
    assert compute_backoff_seconds(2) == 5
    assert compute_backoff_seconds(3) == 10
    assert compute_backoff_seconds(10) == 60


def test_multi_session_poll_planner_selects_unread_sessions_only() -> None:
    planner = MultiSessionPollPlanner(max_sessions_per_cycle=0, probe_interval_seconds=0)
    runtime_states = {
        "a": SessionRuntimeState(),
        "b": SessionRuntimeState(),
        "c": SessionRuntimeState(),
    }
    selected, sessions_index = planner.choose_sessions(
        monitored_sessions=["a", "b", "c"],
        scan_result={
            "success": True,
            "sessions": [
                {"session_name": "a", "unread_count": 2},
                {"session_name": "b", "unread_count": 0},
                {"session_name": "c", "unread_count": 1},
            ],
        },
        runtime_states=runtime_states,
        now_monotonic=100.0,
    )

    assert selected == ["a", "c"]
    assert sessions_index["a"]["unread_count"] == 2
    assert sessions_index["b"]["unread_count"] == 0


def test_multi_session_poll_planner_skips_backoff_session() -> None:
    planner = MultiSessionPollPlanner(max_sessions_per_cycle=0, probe_interval_seconds=0)
    runtime_states = {
        "a": SessionRuntimeState(backoff_until_monotonic=200.0),
        "b": SessionRuntimeState(),
    }
    selected, _ = planner.choose_sessions(
        monitored_sessions=["a", "b"],
        scan_result={
            "success": True,
            "sessions": [
                {"session_name": "a", "unread_count": 3},
                {"session_name": "b", "unread_count": 1},
            ],
        },
        runtime_states=runtime_states,
        now_monotonic=100.0,
    )

    assert selected == ["b"]
