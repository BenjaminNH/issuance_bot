from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.app.workers.underwriting_worker import UnderwritingWorker
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


class _ConfiguredAdapter:
    carrier_code = "bpic_motor"

    def __init__(
        self,
        *,
        session_status: str = "ready_for_bootstrap",
        preparation_status: str = "ready",
        submission_status: str = "not_implemented",
        payment_artifact: object | None = None,
    ) -> None:
        self.session_status = session_status
        self.preparation_status = preparation_status
        self.submission_status = submission_status
        self.payment_artifact = payment_artifact

    def check_session(self) -> object:
        return type(
            "SessionHealthStub",
            (),
            {
                "status": self.session_status,
                "missing_requirements": [] if self.session_status == "ready_for_bootstrap" else ["bpic_storage_state_path"],
            },
        )()

    def prepare_case(self, case: IssuanceCase) -> object:
        return type(
            "PreparationResultStub",
            (),
            {
                "status": self.preparation_status,
                "missing_case_fields": [] if self.preparation_status == "ready" else ["vehicle_license"],
                "warnings": [],
            },
        )()

    def submit_underwriting(self, case: IssuanceCase) -> object:
        return type("UnderwritingResultStub", (), {"status": self.submission_status, "summary": "stub"})()

    def fetch_payment_artifact(self, case: IssuanceCase) -> object | None:
        return self.payment_artifact


def test_underwriting_worker_marks_missing_carrier_as_needs_review(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                insurance_product_line="unknown_line",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
            )
        )
        session.commit()

        worker = UnderwritingWorker(db_session=session, carrier_adapters={}, channel_adapters={})
        summary = worker.run_once(limit_cases=5)

        refreshed_case = session.get(IssuanceCase, "case-1")
        heartbeat = session.get(WorkerHeartbeat, "underwriting_worker")

    assert summary["selected_count"] == 1
    assert summary["results"][0]["status"] == "needs_human_review"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.NEEDS_HUMAN_REVIEW
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.backlog_count == 1


def test_underwriting_worker_blocks_when_adapter_session_is_unavailable(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                insurance_product_line="motorcycle",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
            )
        )
        session.commit()

        worker = UnderwritingWorker(
            db_session=session,
            carrier_adapters={"bpic_motor": _ConfiguredAdapter(session_status="not_configured")},
            channel_adapters={},
        )
        summary = worker.run_once(limit_cases=5)

        refreshed_case = session.get(IssuanceCase, "case-1")
        heartbeat = session.get(WorkerHeartbeat, "underwriting_worker")

    assert summary["results"][0]["status"] == "blocked"
    assert summary["results"][0]["session_status"] == "not_configured"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.READY_FOR_UNDERWRITING
    assert refreshed_case.carrier_code == "bpic_motor"
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.backlog_count == 1


def test_underwriting_worker_resets_case_when_submission_not_implemented(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                insurance_product_line="motorcycle",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
            )
        )
        session.commit()

        worker = UnderwritingWorker(
            db_session=session,
            carrier_adapters={"bpic_motor": _ConfiguredAdapter(submission_status="not_implemented")},
            channel_adapters={},
            enable_live_submission=True,
        )
        summary = worker.run_once(limit_cases=5)

        refreshed_case = session.get(IssuanceCase, "case-1")
        heartbeat = session.get(WorkerHeartbeat, "underwriting_worker")

    assert summary["results"][0]["status"] == "not_implemented"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.READY_FOR_UNDERWRITING
    assert refreshed_case.carrier_code == "bpic_motor"
    assert heartbeat is not None
    assert heartbeat.status == "idle"


def test_underwriting_worker_blocks_by_default_when_live_submission_disabled(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                insurance_product_line="motorcycle",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
            )
        )
        session.commit()

        worker = UnderwritingWorker(
            db_session=session,
            carrier_adapters={"bpic_motor": _ConfiguredAdapter(submission_status="submitted")},
            channel_adapters={},
        )
        summary = worker.run_once(limit_cases=5)

        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["results"][0]["status"] == "blocked"
    assert summary["results"][0]["reason"] == "live_submission_disabled"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.READY_FOR_UNDERWRITING


def test_underwriting_worker_delivers_payment_qr_when_artifact_exists(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                insurance_product_line="motorcycle",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
            )
        )
        session.commit()

        sent: dict[str, object] = {}

        class _FakeWeChat:
            def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, object]:
                sent["text"] = text
                sent["session_name"] = session_name
                return {"success": True}

            def send_file(self, file_path: str, *, session_name: str | None = None) -> dict[str, object]:
                sent["file_path"] = file_path
                sent["file_session_name"] = session_name
                return {"success": True}

        artifact = type(
            "PaymentArtifactStub",
            (),
            {
                "artifact_type": "payment_qr_share_image",
                "location": str(tmp_path / "payment-qr-share.png"),
                "summary": "订单号：O123",
            },
        )()
        worker = UnderwritingWorker(
            db_session=session,
            carrier_adapters={"bpic_motor": _ConfiguredAdapter(submission_status="awaiting_payment", payment_artifact=artifact)},
            channel_adapters={"wechat_desktop": _FakeWeChat()},
            enable_live_submission=True,
        )
        summary = worker.run_once(limit_cases=5)

        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["results"][0]["status"] == "awaiting_payment"
    assert summary["results"][0]["payment_artifact"]["location"] == str(tmp_path / "payment-qr-share.png")
    assert summary["results"][0]["payment_delivery"]["delivered"] is True
    assert sent["session_name"] == "testbot"
    assert sent["file_session_name"] == "testbot"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.PAYMENT_QR_SENT
    assert refreshed_case.payment_status == "qr_sent"
