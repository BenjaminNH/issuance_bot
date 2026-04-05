from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from issuance_bot.services.channel_listener import ChannelListenerState


FAILURE_STATUSES = {
    "scan_failed",
    "session_not_visible",
    "click_failed",
    "read_failed",
}


def compute_backoff_seconds(consecutive_errors: int) -> int:
    ladder = [0, 2, 5, 10, 20, 40, 60]
    safe_errors = max(consecutive_errors, 0)
    index = min(safe_errors, len(ladder) - 1)
    return ladder[index]


@dataclass(slots=True)
class SessionRuntimeState:
    listener_state: ChannelListenerState = field(default_factory=ChannelListenerState)
    consecutive_errors: int = 0
    backoff_until_monotonic: float = 0.0
    last_outcome_status: str | None = None
    last_success_at: datetime | None = None
    # Reserved for optional no-unread probing in future versions.
    next_probe_at_monotonic: float = 0.0


@dataclass(slots=True)
class MultiSessionPollPlanner:
    max_sessions_per_cycle: int = 0
    probe_interval_seconds: int = 0

    def choose_sessions(
        self,
        *,
        monitored_sessions: list[str],
        scan_result: dict[str, Any],
        runtime_states: dict[str, SessionRuntimeState],
        now_monotonic: float,
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        sessions_index: dict[str, dict[str, Any]] = {
            str(item.get("session_name")): dict(item)
            for item in list(scan_result.get("sessions") or [])
            if item.get("session_name")
        }

        enabled_probe = self.probe_interval_seconds > 0
        ranked: list[str] = []
        for session_name in monitored_sessions:
            runtime = runtime_states[session_name]
            if runtime.backoff_until_monotonic > now_monotonic:
                continue

            session_meta = sessions_index.get(session_name, {})
            unread_count = int(session_meta.get("unread_count") or 0)
            if unread_count > 0:
                ranked.append(session_name)
                continue

            if enabled_probe and runtime.next_probe_at_monotonic <= now_monotonic:
                ranked.append(session_name)

        ranked.sort(
            key=lambda session_name: (
                -int(sessions_index.get(session_name, {}).get("unread_count") or 0),
                runtime_states[session_name].last_success_at.timestamp()
                if runtime_states[session_name].last_success_at is not None
                else 0.0,
                session_name,
            )
        )

        if self.max_sessions_per_cycle > 0:
            ranked = ranked[: self.max_sessions_per_cycle]
        return ranked, sessions_index
