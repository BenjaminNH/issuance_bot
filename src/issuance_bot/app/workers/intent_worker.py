from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

from issuance_bot.infra.db.repositories import IntentRepository
from issuance_bot.services.intent_rule_engine import IntentRuleEngine


def worker_summary() -> dict[str, object]:
    return {
        "worker": "intent_worker",
        "status": "configured",
        "capabilities": {
            "name": "intent.worker",
            "configured": True,
            "status": "configured",
            "details": "Rule-based intent worker processes pending inbound events into intent runs and cases.",
        },
    }


@dataclass(slots=True)
class IntentWorker:
    db_session: Session

    def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, Any]:
        repository = IntentRepository(self.db_session)
        session_ids = repository.list_pending_session_ids(limit=limit_sessions)
        engine = IntentRuleEngine(self.db_session)

        results = [engine.process_session(session_id=session_id, window_size=window_size) for session_id in session_ids]
        processed_count = sum(1 for result in results if result.get("status") == "processed")
        return {
            "worker": "intent_worker",
            "status": "completed",
            "selected_count": len(session_ids),
            "processed_count": processed_count,
            "results": results,
        }
