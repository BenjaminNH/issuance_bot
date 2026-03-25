from __future__ import annotations

from pathlib import Path

from issuance_bot.infra.settings import AppSettings


def test_runtime_directories_are_rooted_under_var_by_default() -> None:
    settings = AppSettings()
    dirs = settings.runtime_directories()

    assert dirs
    assert settings.resolved_sqlite_path.name == "issuance_bot.db"
    assert all(isinstance(path, Path) for path in dirs)


def test_summary_exposes_core_runtime_paths() -> None:
    settings = AppSettings()
    summary = settings.summary()

    assert summary["sqlite_path"]
    assert summary["wechat_download_dir"]


def test_summary_exposes_openrouter_flags() -> None:
    settings = AppSettings(
        llm_provider="openrouter",
        llm_model="mimo-v2-pro",
        openrouter_api_key="sk-test",
    )
    summary = settings.summary()

    assert summary["llm_provider"] == "openrouter"
    assert summary["llm_model"] == "mimo-v2-pro"
    assert summary["openrouter_base_url"] == "https://openrouter.ai/api/v1"
    assert summary["openrouter_api_key_configured"] is True
