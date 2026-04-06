from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from issuance_bot import cli


class _FakeContext:
    def __init__(self, base_dir: Path) -> None:
        self.settings = SimpleNamespace(
            gmail_mailbox_address="bot@example.com",
            bpic_motorcycle_agent_name=None,
            bpic_motorcycle_handler_name=None,
        )
        self.engine = object()
        self.initialized = False
        self.base_dir = base_dir

    def initialize_storage(self) -> None:
        self.initialized = True


def test_cli_bpic_motorcycle_draft_runs_with_defaults(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            captured["settings"] = settings
            return cls()

        def run_motorcycle_draft(
            self,
            *,
            data_dir: Path,
            headless: bool,
            department_name: str,
            agent_name: str,
            handler_name: str,
            policy_email: str | None,
            postal_code: str,
            mobile: str | None,
            include_accident: bool,
            accident_amount: int | None,
        ) -> dict[str, object]:
            captured["data_dir"] = data_dir
            captured["headless"] = headless
            captured["department_name"] = department_name
            captured["agent_name"] = agent_name
            captured["handler_name"] = handler_name
            captured["policy_email"] = policy_email
            captured["postal_code"] = postal_code
            captured["mobile"] = mobile
            captured["include_accident"] = include_accident
            captured["accident_amount"] = accident_amount
            return {
                "status": "completed",
                "summary": "BPIC motorcycle draft automation completed.",
                "result_path": str(tmp_path / "draft-result.json"),
                "resolved_inputs": {
                    "policy_email": policy_email,
                    "mobile": "18673456229",
                    "accident_amount": accident_amount,
                },
                "stages": [
                    {
                        "stage": "draft_ready",
                        "key_fields": {
                            "plate_no": "湘L34368",
                            "vehicle_model": "爱玛AM800DQT-14G电动两轮轻便摩托车",
                            "agent_name": agent_name,
                            "handler_name": handler_name,
                        },
                    }
                ],
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-run-motorcycle-draft", "--data-dir", "var/test-file"])

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert context.initialized is True
    assert captured["data_dir"] == Path("var/test-file").resolve()
    assert captured["headless"] is True
    assert captured["department_name"] == "43100004--湖南郴州中心支公司直销业务二部"
    assert captured["agent_name"] == "陈永辉"
    assert captured["handler_name"] == "王艳"
    assert captured["policy_email"] == "bot@example.com"
    assert captured["postal_code"] == "423000"
    assert captured["mobile"] is None
    assert captured["include_accident"] is False
    assert captured["accident_amount"] is None
    assert "BPIC 摩托车录单草稿已完成。" in captured_io.out
    assert str(tmp_path / "draft-result.json") in captured_io.out
    assert "保单邮箱: bot@example.com" in captured_io.out


def test_cli_bpic_motorcycle_draft_accepts_overrides(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def run_motorcycle_draft(self, **kwargs: object) -> dict[str, object]:
            captured.update(kwargs)
            return {
                "status": "completed",
                "summary": "ok",
                "result_path": str(tmp_path / "draft-result.json"),
                "resolved_inputs": {"policy_email": kwargs["policy_email"], "mobile": kwargs["mobile"]},
                "stages": [],
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-run-motorcycle-draft",
            "--visible",
            "--department",
            "dept-001",
            "--agent",
            "agent-001",
            "--handler",
            "handler-001",
            "--policy-email",
            "override@example.com",
            "--postal-code",
            "410000",
            "--mobile",
            "13800138000",
            "--include-accident",
            "--accident-amount",
            "300",
        ]
    )

    capsys.readouterr()
    assert exit_code == 0
    assert captured["headless"] is False
    assert captured["department_name"] == "dept-001"
    assert captured["agent_name"] == "agent-001"
    assert captured["handler_name"] == "handler-001"
    assert captured["policy_email"] == "override@example.com"
    assert captured["postal_code"] == "410000"
    assert captured["mobile"] == "13800138000"
    assert captured["include_accident"] is True
    assert captured["accident_amount"] == 300


def test_cli_bpic_motorcycle_draft_uses_settings_for_agent_and_handler(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    context.settings.bpic_motorcycle_agent_name = "陈永辉"
    context.settings.bpic_motorcycle_handler_name = "王艳"
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def run_motorcycle_draft(self, **kwargs: object) -> dict[str, object]:
            captured.update(kwargs)
            return {
                "status": "completed",
                "summary": "ok",
                "result_path": str(tmp_path / "draft-result.json"),
                "resolved_inputs": {"policy_email": kwargs["policy_email"]},
                "stages": [],
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-run-motorcycle-draft", "--data-dir", "var/test-file"])

    capsys.readouterr()
    assert exit_code == 0
    assert captured["agent_name"] == "陈永辉"
    assert captured["handler_name"] == "王艳"


def test_cli_bpic_motorcycle_payment_qr_runs_live_command(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def run_motorcycle_payment_qr(self, **kwargs: object) -> dict[str, object]:
            captured.update(kwargs)
            return {
                "status": "completed",
                "summary": "ok",
                "result_path": str(tmp_path / "payment-qr-result.json"),
                "underwriting_submission": {
                    "feedback": {
                        "order_no": "O431003302026015406",
                        "proposal_numbers": {"ci": "P-CI-001"},
                    }
                },
                "payment_qr": {
                    "qr_share_image_path": str(tmp_path / "payment-qr-share.png"),
                    "last_pay_deadline": "2026-04-06 23:59:59",
                },
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-run-motorcycle-payment-qr", "--data-dir", "var/test-file", "--visible"])

    captured_io = capsys.readouterr()
    assert exit_code == 0
    assert captured["data_dir"] == Path("var/test-file").resolve()
    assert captured["headless"] is False
    assert "BPIC 摩托车提交核保与支付二维码保存已完成。" in captured_io.out
    assert "订单号: O431003302026015406" in captured_io.out
    assert str(tmp_path / "payment-qr-share.png") in captured_io.out


def test_cli_bpic_motorcycle_payment_qr_runs_live_flow(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def run_motorcycle_payment_qr(self, **kwargs: object) -> dict[str, object]:
            captured.update(kwargs)
            return {
                "status": "completed",
                "summary": "ok",
                "result_path": str(tmp_path / "payment-qr-result.json"),
                "underwriting_submission": {
                    "feedback": {
                        "order_no": "O123456789",
                        "proposal_numbers": {"ci": "TQ0001"},
                    }
                },
                "payment_qr": {
                    "qr_share_image_path": str(tmp_path / "payment-qr-share.png"),
                    "last_pay_deadline": "2026-04-06 23:59:59",
                },
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(
        [
            "bpic-run-motorcycle-payment-qr",
            "--data-dir",
            "var/test-file",
            "--visible",
            "--include-accident",
            "--accident-amount",
            "200",
        ]
    )

    output = capsys.readouterr().out
    assert exit_code == 0
    assert captured["data_dir"] == Path("var/test-file").resolve()
    assert captured["headless"] is False
    assert captured["include_accident"] is True
    assert captured["accident_amount"] == 200
    assert "订单号: O123456789" in output
    assert "支付码分享图:" in output


def test_cli_bpic_motorcycle_payment_qr_reports_qr_failure(monkeypatch, capsys, tmp_path: Path) -> None:
    context = _FakeContext(tmp_path)

    monkeypatch.setattr(cli, "build_app_context", lambda env_file=None, echo_sql=False: context)

    class _FakeAdapter:
        @classmethod
        def from_settings(cls, settings: object) -> "_FakeAdapter":
            return cls()

        def run_motorcycle_payment_qr(self, **kwargs: object) -> dict[str, object]:
            return {
                "status": "submitted_without_payment_qr",
                "summary": "partial",
                "result_path": str(tmp_path / "payment-qr-result.json"),
                "underwriting_submission": {
                    "feedback": {
                        "order_no": "O123456789",
                        "proposal_numbers": {"ci": "TQ0001"},
                    }
                },
                "payment_qr": {
                    "ok": False,
                    "reason": "payment_query_not_found",
                },
            }

    monkeypatch.setattr(cli, "BpicMotorAdapter", _FakeAdapter)

    exit_code = cli.main(["bpic-run-motorcycle-payment-qr", "--data-dir", "var/test-file", "--visible"])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "BPIC 摩托车已提交核保，但支付二维码未保存成功。" in output
    assert "支付二维码阶段结果: payment_query_not_found" in output
