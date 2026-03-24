from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            wechat_window_title="微信",
            resolved_wechat_download_dir=base_dir / "downloads",
            resolved_wechat_screenshot_dir=base_dir / "screenshots",
            resolved_sqlite_path=base_dir / "db" / "issuance_bot.db",
        )
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_channel_sync_once_prints_worker_summary(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        def __init__(self, *, window_title: str, save_dir: Path, screenshot_dir: Path) -> None:
            captured["window_title"] = window_title
            captured["save_dir"] = save_dir
            captured["screenshot_dir"] = screenshot_dir

    class _FakeWorker:
        def __init__(self, *, adapter: object, db_session: object, session_name: str, max_last_n: int) -> None:
            captured["adapter"] = adapter
            captured["db_session"] = db_session
            captured["session_name"] = session_name
            captured["max_last_n"] = max_last_n

        def run_once(self) -> dict[str, object]:
            return {"status": "ingested", "ingest": {"created_events": 2}}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "WeChatDesktopAdapter", _FakeAdapter)
    monkeypatch.setattr(cli, "ChannelIngestWorker", _FakeWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(["channel-sync-once", "--session", "testbot", "--max-last-n", "30"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["session_name"] == "testbot"
    assert captured["max_last_n"] == 30
    assert payload["status"] == "ingested"
