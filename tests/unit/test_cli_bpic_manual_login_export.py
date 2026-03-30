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


def test_cli_bpic_manual_login_export_runs(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            captured["settings"] = settings
            return cls()

        def manual_login_export(self, *, target: str) -> dict[str, object]:
            captured["target"] = target
            return {
                "status": "authenticated",
                "summary": "Manual BPIC login export completed.",
                "storage_state_path": str(tmp_path / "state.json"),
                "diagnostics": {
                    "browser_profile_dir": str(tmp_path / "profile"),
                    "bootstrap_state_path": str(tmp_path / "login-bootstrap-state.json"),
                },
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-manual-login-export", "--target", "home"])

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert context.initialized is True
    assert captured["target"] == "home"
    assert "已打开可手动登录的 BPIC 浏览器。" in captured_io.out
    assert "输入 dump" in captured_io.out
    assert "手动登录导出完成。" in captured_io.out
    assert str(tmp_path / "state.json") in captured_io.out
