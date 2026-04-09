from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlmodel import Session

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.adapters.llm.openrouter import OpenRouterChatAdapter
from issuance_bot.infra.db.repositories import IntentRepository
from issuance_bot.infra.settings import AppSettings, load_settings
from issuance_bot.services.intent_llm_evaluator import IntentLlmEvaluator
from issuance_bot.services.intent_rule_engine import IntentRuleEngine


def llm_requirements(settings: AppSettings) -> list[str]:
    llm_provider = getattr(settings, "llm_provider", "disabled")
    llm_model = getattr(settings, "llm_model", None)
    openrouter_api_key = getattr(settings, "openrouter_api_key", None)
    if llm_provider == "disabled":
        return ["llm_provider"]
    if llm_provider != "openrouter":
        return ["llm_provider_supported"]
    missing: list[str] = []
    if not llm_model:
        missing.append("llm_model")
    if not openrouter_api_key:
        missing.append("openrouter_api_key")
    return missing


def build_llm_evaluator(
    settings: AppSettings,
    *,
    http_client: httpx.Client | None = None,
) -> IntentLlmEvaluator:
    requirements = llm_requirements(settings)
    if requirements:
        raise RuntimeError(f"LLM evaluator is not configured: {', '.join(requirements)}")
    adapter = OpenRouterChatAdapter(
        api_key=str(settings.openrouter_api_key),
        model=str(settings.llm_model),
        base_url=getattr(settings, "openrouter_base_url", "https://openrouter.ai/api/v1"),
        extra_headers=getattr(settings, "openrouter_extra_headers", None),
        http_client=http_client,
    )
    return IntentLlmEvaluator(adapter)


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    requirements = llm_requirements(app_settings)
    return {
        "worker": "intent_worker",
        "status": "configured" if not requirements else "partially_configured",
        "capabilities": {
            "name": "intent.worker",
            "configured": True,
            "status": "configured" if not requirements else "partially_configured",
            "details": "Intent worker processes pending inbound events into intent runs and cases, with optional OpenRouter LLM evaluation.",
            "llm_provider": getattr(app_settings, "llm_provider", "disabled"),
            "llm_model": getattr(app_settings, "llm_model", None),
            "openrouter_api_key_configured": bool(getattr(app_settings, "openrouter_api_key", None)),
            "requires": requirements,
        },
    }


@dataclass(slots=True)
class IntentWorker:
    db_session: Session
    settings: AppSettings | None = None
    llm_evaluator: Any | None = None
    allow_rule_fallback_on_llm_error: bool = False
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, Any]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="intent_worker",
            worker_key="intent_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="selecting")
        try:
            repository = IntentRepository(self.db_session)
            session_ids = repository.list_pending_session_ids(limit=limit_sessions)
            engine = IntentRuleEngine(
                self.db_session,
                settings=self.settings or load_settings(),
                llm_evaluator=self.llm_evaluator,
                allow_rule_fallback_on_llm_error=self.allow_rule_fallback_on_llm_error,
            )

            results = [engine.process_session(session_id=session_id, window_size=window_size) for session_id in session_ids]
            processed_count = sum(
                1
                for result in results
                if result.get("status") in {"processed", "processed_with_rule_fallback", "processed_split"}
            )
            summary = {
                "worker": "intent_worker",
                "status": "completed",
                "selected_count": len(session_ids),
                "processed_count": processed_count,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=max(len(session_ids) - processed_count, 0),
                diagnostics_json={
                    "selected_count": len(session_ids),
                    "result_statuses": [str(result.get("status")) for result in results],
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="evaluating")
            raise
