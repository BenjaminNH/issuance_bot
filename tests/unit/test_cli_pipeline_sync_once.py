from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            resolved_sqlite_path=base_dir / "db" / "issuance_bot.db",
            wechat_window_title="微信",
            resolved_wechat_download_dir=base_dir / "var" / "downloads",
            resolved_wechat_screenshot_dir=base_dir / "var" / "screenshots",
            resolved_ocr_result_dir=base_dir / "var" / "ocr",
            resolved_mail_dir=base_dir / "var" / "mail",
        )
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_pipeline_sync_once_prints_worker_summary(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)
    monkeypatch.setattr(cli, "ocr_requirements", lambda settings: [])
    monkeypatch.setattr(cli, "build_ocr_provider", lambda settings: "ocr-provider")
    monkeypatch.setattr(cli, "build_carrier_adapters", lambda settings: {"bpic_motor": "adapter"})

    class _FakeAdapter:
        def __init__(self, **kwargs: object) -> None:
            captured["adapter_kwargs"] = kwargs

    class _FakeChannelWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["channel_worker_kwargs"] = kwargs

        def run_once(self) -> dict[str, object]:
            return {"status": "ingested"}

    class _FakeOcrWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["ocr_worker_kwargs"] = kwargs

        def run_once(self, *, limit: int) -> dict[str, object]:
            captured["ocr_limit"] = limit
            return {"status": "completed"}

    class _FakeIntentWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["intent_worker_kwargs"] = kwargs

        def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, object]:
            captured["limit_sessions"] = limit_sessions
            captured["window_size"] = window_size
            return {"status": "completed"}

    class _FakeUnderwritingWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["underwriting_worker_kwargs"] = kwargs

    class _FakePipelineWorker:
        def __init__(
            self,
            *,
            channel_worker: object,
            ocr_worker: object,
            intent_worker: object,
            mail_worker: object,
            underwriting_worker: object,
        ) -> None:
            captured["pipeline_workers"] = {
                "channel_worker": channel_worker,
                "ocr_worker": ocr_worker,
                "intent_worker": intent_worker,
                "mail_worker": mail_worker,
                "underwriting_worker": underwriting_worker,
            }

        def run_once(self, *, ocr_limit: int, limit_sessions: int, window_size: int, limit_cases: int) -> dict[str, object]:
            captured["pipeline_args"] = {
                "ocr_limit": ocr_limit,
                "limit_sessions": limit_sessions,
                "window_size": window_size,
                "limit_cases": limit_cases,
            }
            return {"status": "completed", "channel": {"status": "ingested"}}

    class _FakeSessionScope:
        def __init__(self, engine: object) -> None:
            captured["engine"] = engine

        def __enter__(self) -> object:
            return "db-session"

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(cli, "WeChatDesktopAdapter", _FakeAdapter)
    monkeypatch.setattr(cli, "ChannelIngestWorker", _FakeChannelWorker)
    monkeypatch.setattr(cli, "OcrWorker", _FakeOcrWorker)
    monkeypatch.setattr(cli, "IntentWorker", _FakeIntentWorker)
    monkeypatch.setattr(cli, "MailIngestWorker", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(cli, "UnderwritingWorker", _FakeUnderwritingWorker)
    monkeypatch.setattr(cli, "PipelineWorker", _FakePipelineWorker)
    monkeypatch.setattr(cli, "session_scope", lambda engine: _FakeSessionScope(engine))

    exit_code = cli.main(
        [
            "pipeline-sync-once",
            "--session",
            "testbot",
            "--max-last-n",
            "30",
            "--ocr-limit",
            "6",
                "--limit-sessions",
                "5",
                "--window-size",
                "15",
                "--limit-cases",
                "4",
            ]
        )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert context.initialized is True
    assert captured["intent_worker_kwargs"]["db_session"] == "db-session"
    assert captured["pipeline_workers"]["mail_worker"].db_session == "db-session"
    assert captured["underwriting_worker_kwargs"]["db_session"] == "db-session"
    assert captured["pipeline_args"] == {"ocr_limit": 6, "limit_sessions": 5, "window_size": 15, "limit_cases": 4}
    assert payload["status"] == "completed"
