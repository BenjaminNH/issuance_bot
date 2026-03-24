from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session

from issuance_bot.app.workers.channel_worker import ChannelWorker
from issuance_bot.services.channel_event_ingest import ChannelEventIngestService
from issuance_bot.services.channel_listener import ChannelListenerState


@dataclass(slots=True)
class ChannelIngestWorker:
    adapter: Any
    db_session: Session
    session_name: str
    max_last_n: int = 20
    state: ChannelListenerState = field(default_factory=ChannelListenerState)

    def run_once(self) -> dict[str, object]:
        ingest_service = ChannelEventIngestService(self.db_session)
        if not self.state.previous_window(self.session_name):
            seeded_window = ingest_service.load_recent_window(
                session_name=self.session_name,
                limit=self.max_last_n,
            )
            if seeded_window:
                self.state.mark_previous_window(self.session_name, seeded_window)

        worker = ChannelWorker(
            adapter=self.adapter,
            session_name=self.session_name,
            state=self.state,
            max_last_n=self.max_last_n,
        )
        outcome = worker.poll_once()
        outcome_payload = {
            "status": outcome.status,
            "session_name": outcome.session_name,
            "unread_count": outcome.unread_count,
            "window_size": outcome.window_size,
            "new_message_count": len(outcome.new_messages),
            "details": outcome.details,
        }
        ingest_summary = ingest_service.ingest_poll_outcome(outcome, media_adapter=self.adapter)
        return {
            "status": "ingested" if ingest_summary.status == "ingested" else outcome.status,
            "worker_outcome": outcome_payload,
            "ingest": ingest_summary.as_dict(),
        }
