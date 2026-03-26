from __future__ import annotations

from pathlib import Path

from issuance_bot import cli


class _FakeContext:
    def __init__(self) -> None:
        self.engine = object()
        self.initialized = False

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_webui_starts_uvicorn_server(monkeypatch, tmp_path: Path) -> None:
    context = _FakeContext()
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    def _fake_build_webui_app(*, engine: object, refresh_seconds: int, stale_after_seconds: int) -> object:
        captured["engine"] = engine
        captured["refresh_seconds"] = refresh_seconds
        captured["stale_after_seconds"] = stale_after_seconds
        return "web-app"

    monkeypatch.setattr(cli, "_build_webui_app", _fake_build_webui_app)

    def _fake_run_webui_server(*, app: object, host: str, port: int, reload: bool) -> None:
        captured["run"] = {"app": app, "host": host, "port": port, "reload": reload}

    monkeypatch.setattr(cli, "_run_webui_server", _fake_run_webui_server)

    exit_code = cli.main(
        [
            "webui",
            "--host",
            "0.0.0.0",
            "--port",
            "9012",
            "--refresh-seconds",
            "7",
            "--stale-after-seconds",
            "120",
            "--reload",
        ]
    )

    assert exit_code == 0
    assert context.initialized is True
    assert captured["engine"] == context.engine
    assert captured["refresh_seconds"] == 7
    assert captured["stale_after_seconds"] == 120
    assert captured["run"] == {"app": "web-app", "host": "0.0.0.0", "port": 9012, "reload": True}
