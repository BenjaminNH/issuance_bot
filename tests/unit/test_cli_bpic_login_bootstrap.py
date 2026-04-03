from __future__ import annotations

import json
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


def test_cli_bpic_login_bootstrap_prints_result(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            captured["settings"] = settings
            return cls()

        def bootstrap_login(
            self,
            *,
            username: str | None,
            password: str | None,
            wait_for_scan_seconds: int,
            poll_interval_seconds: int,
            headless: bool,
            progress_callback=None,
        ) -> object:
            captured["username"] = username
            captured["password"] = password
            captured["wait_for_scan_seconds"] = wait_for_scan_seconds
            captured["poll_interval_seconds"] = poll_interval_seconds
            captured["headless"] = headless
            if progress_callback is not None:
                progress_callback(
                    "qr_ready",
                    {
                        "qr_image_path": str(tmp_path / "qr.png"),
                        "qr_share_image_path": str(tmp_path / "qr-share.png"),
                        "qr_expires_at": "2026-03-26T11:03:09+08:00",
                    },
                )
                progress_callback(
                    "shared_account_confirmed",
                    {
                        "modal_message": "该账号已登陆，是否注销并从当前设备重新登陆？",
                        "confirm_button_label": "确认",
                    },
                )
                progress_callback(
                    "scan_observation",
                    {
                        "proposal_page_state": "shell_reached",
                        "proposal_final_url": "https://biz.bpic.com.cn/motor/pspcc/app/#/proposal/proposalnew/",
                    },
                )
            return SimpleNamespace(
                status="qr_ready",
                summary="QR code captured and waiting for scan.",
                qr_image_path=str(tmp_path / "qr.png"),
                qr_share_image_path=str(tmp_path / "qr-share.png"),
                qr_expires_at="2026-03-26T11:03:09+08:00",
                storage_state_path=str(tmp_path / "state.json"),
                page_screenshot_path=str(tmp_path / "page.png"),
                diagnostics={"login_state": "awaiting_scan"},
            )

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-login-bootstrap",
            "--username",
            "user-001",
            "--password",
            "secret-001",
            "--wait-seconds",
            "30",
            "--poll-seconds",
            "3",
        ]
    )

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert context.initialized is True
    assert captured["username"] == "user-001"
    assert captured["password"] == "secret-001"
    assert captured["wait_for_scan_seconds"] == 30
    assert captured["poll_interval_seconds"] == 3
    assert captured["headless"] is True
    assert "二维码已生成，请转给管理员扫码。" in captured_io.out
    assert str(tmp_path / "qr.png") in captured_io.out
    assert str(tmp_path / "qr-share.png") in captured_io.out
    assert "检测到账号已在其他设备登录的确认框，已自动点击“确认”。" in captured_io.out
    assert "检测到页面只进入了 proposalnew 骨架，还没有拿到真实登录态。" in captured_io.out
    assert "二维码已准备好。" in captured_io.out
    assert "二维码过期时间: 2026-03-26 11:03:09（北京时间）" in captured_io.out


def test_cli_bpic_login_bootstrap_can_print_json(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def bootstrap_login(
            self,
            *,
            username: str | None,
            password: str | None,
            wait_for_scan_seconds: int,
            poll_interval_seconds: int,
            headless: bool,
            progress_callback=None,
        ) -> object:
            return SimpleNamespace(
                status="qr_ready",
                summary="QR code captured and waiting for scan.",
                qr_image_path=str(tmp_path / "qr.png"),
                qr_share_image_path=str(tmp_path / "qr-share.png"),
                qr_expires_at="2026-03-26T11:03:09+08:00",
                storage_state_path=None,
                page_screenshot_path=str(tmp_path / "page.png"),
                diagnostics={"login_state": "awaiting_scan"},
            )

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-login-bootstrap",
            "--username",
            "user-001",
            "--password",
            "secret-001",
            "--json",
        ]
    )

    captured_io = capsys.readouterr()
    payload = json.loads(captured_io.out)
    assert exit_code == 0
    assert payload["status"] == "qr_ready"


def test_cli_bpic_login_bootstrap_can_open_visible_browser(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def bootstrap_login(
            self,
            *,
            username: str | None,
            password: str | None,
            wait_for_scan_seconds: int,
            poll_interval_seconds: int,
            headless: bool,
            progress_callback=None,
        ) -> object:
            captured["headless"] = headless
            if progress_callback is not None:
                progress_callback(
                    "bootstrap_start",
                    {
                        "browser_profile_dir": str(tmp_path / "profile"),
                        "storage_state_path": str(tmp_path / "state.json"),
                        "wait_for_scan_seconds": 300,
                        "poll_interval_seconds": 5,
                        "headless": headless,
                    },
                )
            return SimpleNamespace(
                status="missing_credentials",
                summary="BPIC login bootstrap requires username and password.",
                diagnostics={},
            )

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-login-bootstrap",
            "--headed",
        ]
    )

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert captured["headless"] is False
    assert "浏览器模式: 可见窗口" in captured_io.out
