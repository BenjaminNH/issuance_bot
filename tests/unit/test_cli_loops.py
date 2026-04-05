from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            wechat_window_title="微信",
            wechat_poll_seconds=12,
            resolved_wechat_monitored_sessions=["from-env-a", "from-env-b"],
            resolved_wechat_download_dir=base_dir / "downloads",
            resolved_wechat_screenshot_dir=base_dir / "screenshots",
        )
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_channel_sync_loop_uses_cli_sessions(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        def __init__(self, *, window_title: str, save_dir: Path, screenshot_dir: Path) -> None:
            captured["window_title"] = window_title
            captured["save_dir"] = save_dir
            captured["screenshot_dir"] = screenshot_dir

    class _FakeWorker:
        def __init__(
            self,
            *,
            adapter: object,
            db_session: object,
            session_names: list[str],
            max_last_n: int,
            max_sessions_per_cycle: int,
            probe_interval_seconds: int,
            poll_seconds: int,
        ) -> None:
            captured["session_names"] = session_names
            captured["max_last_n"] = max_last_n
            captured["max_sessions_per_cycle"] = max_sessions_per_cycle
            captured["probe_interval_seconds"] = probe_interval_seconds
            captured["poll_seconds"] = poll_seconds

        def run_loop(self, *, run_seconds: int) -> dict[str, object]:
            captured["run_seconds"] = run_seconds
            return {"worker": "channel_multi_ingest_worker", "status": "completed", "cycles": 1}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "WeChatDesktopAdapter", _FakeAdapter)
    monkeypatch.setattr(cli, "ChannelMultiIngestWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(
        [
            "channel-sync-loop",
            "--session",
            "a",
            "--session",
            "b",
            "--poll-seconds",
            "7",
            "--max-last-n",
            "30",
            "--run-seconds",
            "50",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["session_names"] == ["a", "b"]
    assert captured["poll_seconds"] == 7
    assert captured["run_seconds"] == 50
    assert payload["status"] == "completed"


def test_cli_orchestrator_commands(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeOrchestratorWorker:
        def __init__(
            self,
            *,
            db_session: object,
            settings: object,
            allow_rule_fallback_on_llm_error: bool,
        ) -> None:
            captured["allow_rule_fallback"] = allow_rule_fallback_on_llm_error

        def run_once(
            self,
            *,
            ocr_limit: int,
            limit_sessions: int,
            window_size: int,
            mail_max_results: int,
            limit_cases: int,
        ) -> dict[str, object]:
            captured["run_once_args"] = {
                "ocr_limit": ocr_limit,
                "limit_sessions": limit_sessions,
                "window_size": window_size,
                "mail_max_results": mail_max_results,
                "limit_cases": limit_cases,
            }
            return {"worker": "orchestrator_worker", "status": "completed", "has_activity": False}

        def run_loop(
            self,
            *,
            ocr_limit: int,
            limit_sessions: int,
            window_size: int,
            mail_max_results: int,
            limit_cases: int,
            idle_sleep_seconds: int,
            active_sleep_seconds: int,
            run_seconds: int,
        ) -> dict[str, object]:
            captured["run_loop_args"] = {
                "ocr_limit": ocr_limit,
                "limit_sessions": limit_sessions,
                "window_size": window_size,
                "mail_max_results": mail_max_results,
                "limit_cases": limit_cases,
                "idle_sleep_seconds": idle_sleep_seconds,
                "active_sleep_seconds": active_sleep_seconds,
                "run_seconds": run_seconds,
            }
            return {"worker": "orchestrator_worker", "status": "completed", "cycles": 2}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "OrchestratorWorker", _FakeOrchestratorWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    sync_exit = cli.main(["orchestrator-sync-once", "--allow-rule-fallback"])
    sync_payload = json.loads(capsys.readouterr().out)
    assert sync_exit == 0
    assert sync_payload["status"] == "completed"
    assert captured["allow_rule_fallback"] is True
    assert captured["run_once_args"] == {
        "ocr_limit": 10,
        "limit_sessions": 10,
        "window_size": 20,
        "mail_max_results": 25,
        "limit_cases": 5,
    }

    loop_exit = cli.main(
        [
            "orchestrator-loop",
            "--idle-sleep-seconds",
            "11",
            "--active-sleep-seconds",
            "4",
            "--run-seconds",
            "60",
        ]
    )
    loop_payload = json.loads(capsys.readouterr().out)
    assert loop_exit == 0
    assert loop_payload["status"] == "completed"
    assert captured["run_loop_args"]["idle_sleep_seconds"] == 11
    assert captured["run_loop_args"]["active_sleep_seconds"] == 4
    assert captured["run_loop_args"]["run_seconds"] == 60
