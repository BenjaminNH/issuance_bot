from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from sqlmodel import Session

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

    def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, Any]:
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
            if result.get("status") in {"processed", "processed_with_rule_fallback"}
        )
        return {
            "worker": "intent_worker",
            "status": "completed",
            "selected_count": len(session_ids),
            "processed_count": processed_count,
            "results": results,
        }
