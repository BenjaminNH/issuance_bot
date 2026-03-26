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


def test_cli_bpic_open_manual_profile_uses_saved_profile(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            captured["settings"] = settings
            return cls()

        def open_manual_profile(self, *, target: str) -> dict[str, object]:
            captured["target"] = target
            return {
                "status": "opened",
                "summary": "Opened BPIC manual profile.",
                "browser_profile_dir": str(tmp_path / "profile"),
                "target_url": "https://biz.bpic.com.cn/motor/pspcc/app/#/proposal/proposalnew/",
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-open-manual-profile", "--target", "proposalnew"])

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert context.initialized is True
    assert captured["target"] == "proposalnew"
    assert "已打开 BPIC 手动操作浏览器。" in captured_io.out
    assert "proposalnew" in captured_io.out
