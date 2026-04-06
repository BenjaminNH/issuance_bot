from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            resolved_sqlite_path=base_dir / "db" / "issuance_bot.db",
        )
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_underwriting_sync_once_prints_worker_summary(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)
    monkeypatch.setattr(cli, "build_carrier_adapters", lambda settings: {"bpic_motor": "adapter"})

    class _FakeWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["worker_kwargs"] = kwargs

        def run_once(self, *, limit_cases: int) -> dict[str, object]:
            captured["limit_cases"] = limit_cases
            return {"status": "completed", "selected_count": 1, "results": [{"status": "blocked"}]}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "UnderwritingWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(["underwriting-sync-once", "--limit-cases", "4"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["worker_kwargs"]["db_session"] == "db-session"
    assert captured["worker_kwargs"]["enable_live_submission"] is False
    assert captured["limit_cases"] == 4
    assert payload["status"] == "completed"


def test_cli_underwriting_sync_once_supports_live_submission_opt_in(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)
    monkeypatch.setattr(cli, "build_carrier_adapters", lambda settings: {"bpic_motor": "adapter"})

    class _FakeWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["worker_kwargs"] = kwargs

        def run_once(self, *, limit_cases: int) -> dict[str, object]:
            return {"status": "completed", "selected_count": 0, "results": []}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "UnderwritingWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(["underwriting-sync-once", "--allow-live-submission"])

    _ = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert captured["worker_kwargs"]["enable_live_submission"] is True
