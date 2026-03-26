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

    def __init__(self, *, session_status: str = "ready_for_bootstrap", preparation_status: str = "ready", submission_status: str = "not_implemented") -> None:
        self.session_status = session_status
        self.preparation_status = preparation_status
        self.submission_status = submission_status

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

        worker = UnderwritingWorker(db_session=session, carrier_adapters={})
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
