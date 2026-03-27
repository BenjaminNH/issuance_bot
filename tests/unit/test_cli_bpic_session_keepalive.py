from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace()
        self.engine = object()
        self.initialized = False
        self.base_dir = base_dir

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_bpic_session_keepalive_runs_with_saved_profile(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            captured["settings"] = settings
            return cls()

        def run_session_keepalive(
            self,
            *,
            interval_seconds: int,
            max_cycles: int | None,
            target: str,
            progress_callback=None,
        ) -> dict[str, object]:
            captured["interval_seconds"] = interval_seconds
            captured["max_cycles"] = max_cycles
            captured["target"] = target
            if progress_callback is not None:
                progress_callback(
                    "heartbeat_ok",
                    {
                        "cycle_count": 1,
                        "proposal_page_state": "workbench_ready",
                        "heartbeat_path": str(tmp_path / "keepalive.json"),
                    },
                )
            return {
                "status": "completed",
                "summary": "BPIC session keepalive completed.",
                "cycle_count": 1,
                "heartbeat_path": str(tmp_path / "keepalive.json"),
                "storage_state_path": str(tmp_path / "state.json"),
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-session-keepalive",
            "--interval-seconds",
            "120",
            "--max-cycles",
            "1",
            "--target",
            "proposalnew",
        ]
    )

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert context.initialized is True
    assert captured["interval_seconds"] == 120
    assert captured["max_cycles"] == 1
    assert captured["target"] == "proposalnew"
    assert "BPIC 保活已启动。" in captured_io.out
    assert "保活心跳正常" in captured_io.out
    assert str(tmp_path / "keepalive.json") in captured_io.out
