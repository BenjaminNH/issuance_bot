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


def test_cli_intent_sync_once_prints_worker_summary(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["worker_kwargs"] = kwargs

        def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, object]:
            captured["limit_sessions"] = limit_sessions
            captured["window_size"] = window_size
            return {"status": "completed", "selected_count": 1, "results": [{"intent": "new_issuance_request"}]}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "IntentWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(["intent-sync-once", "--limit-sessions", "5", "--window-size", "15"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["worker_kwargs"]["db_session"] == "db-session"
    assert captured["limit_sessions"] == 5
    assert captured["window_size"] == 15
    assert payload["status"] == "completed"
