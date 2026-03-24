from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            resolved_sqlite_path=base_dir / "db" / "issuance_bot.db",
            resolved_ocr_result_dir=base_dir / "ocr-results",
            ocr_provider="tencent_ocr",
        )
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_ocr_sync_once_prints_worker_summary(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeWorker:
        def __init__(self, *, db_session: object, provider: object, raw_result_dir: Path) -> None:
            captured["db_session"] = db_session
            captured["provider"] = provider
            captured["raw_result_dir"] = raw_result_dir

        def run_once(self, *, limit: int) -> dict[str, object]:
            captured["limit"] = limit
            return {"status": "completed", "processed_count": 1}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "build_ocr_provider", lambda settings: "provider")
    monkeypatch.setattr(cli, "OcrWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(["ocr-sync-once", "--limit", "12"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["limit"] == 12
    assert payload["status"] == "completed"
