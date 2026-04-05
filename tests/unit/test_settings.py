from __future__ import annotations

from pathlib import Path

from issuance_bot.infra.settings import AppSettings, load_settings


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
    assert summary["bpic_accident_products_path"]



def test_resolved_bpic_accident_products_path_uses_override(tmp_path: Path) -> None:
    settings = AppSettings(
        app_data_dir=tmp_path / "var",
        bpic_accident_products_path=tmp_path / "config" / "bpic-accident-products.json",
    )

    assert settings.resolved_bpic_accident_products_path == (tmp_path / "config" / "bpic-accident-products.json").resolve()


def test_resolved_bpic_accident_products_path_prefers_local_file(tmp_path: Path, monkeypatch) -> None:
    local_path = tmp_path / "config" / "bpic_motor_accident_products.local.json"
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    settings = AppSettings(app_data_dir=tmp_path / "var")

    assert settings.resolved_bpic_accident_products_path == local_path.resolve()


def test_resolved_bpic_accident_products_path_falls_back_to_example(tmp_path: Path, monkeypatch) -> None:
    example_path = tmp_path / "config" / "bpic_motor_accident_products.example.json"
    example_path.parent.mkdir(parents=True, exist_ok=True)
    example_path.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    settings = AppSettings(app_data_dir=tmp_path / "var")

    assert settings.resolved_bpic_accident_products_path == example_path.resolve()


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


def test_load_settings_uses_default_dotenv_when_present(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "ISSUANCE_BOT_TENCENT_SECRET_ID=test-secret-id",
                "ISSUANCE_BOT_TENCENT_SECRET_KEY=test-secret-key",
                "ISSUANCE_BOT_BPIC_MOTORCYCLE_AGENT_NAME=陈永辉",
                "ISSUANCE_BOT_BPIC_MOTORCYCLE_HANDLER_NAME=王艳",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = load_settings()

    assert settings.tencent_secret_id == "test-secret-id"
    assert settings.tencent_secret_key == "test-secret-key"
    assert settings.bpic_motorcycle_agent_name == "陈永辉"
    assert settings.bpic_motorcycle_handler_name == "王艳"
def test_summary_exposes_bpic_motorcycle_people_defaults() -> None:
    settings = AppSettings(
        bpic_motorcycle_agent_name="陈永辉",
        bpic_motorcycle_handler_name="王艳",
    )

    summary = settings.summary()

    assert summary["bpic_motorcycle_agent_name"] == "陈永辉"
    assert summary["bpic_motorcycle_handler_name"] == "王艳"

