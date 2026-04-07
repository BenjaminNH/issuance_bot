from __future__ import annotations

from datetime import timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from issuance_bot.app.workers.orchestrator_worker import OrchestratorWorker
from issuance_bot.domain.enums import CaseStatus, MessageType, ProcessingStatus
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OutboundMessage, utc_now
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def _coerce_utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class _StubMailWorker:
    def __init__(self) -> None:
        self.call_count = 0

    def run_once(self, *, max_results: int = 25) -> dict[str, object]:
        self.call_count += 1
        return {
            "worker": "mail_ingest_worker",
            "status": "completed",
            "poll": {"processed_count": 0},
            "ingest": [],
            "max_results": max_results,
        }


class _StubIdleWorker:
    def __init__(self, worker_name: str) -> None:
        self.worker_name = worker_name

    def run_once(self, *args, **kwargs) -> dict[str, object]:
        return {"worker": self.worker_name, "status": "skipped"}


class _StubOutboundWorker:
    def __init__(self) -> None:
        self.call_count = 0

    def run_once(self, *, limit_messages: int = 10) -> dict[str, object]:
        self.call_count += 1
        return {
            "worker": "wechat_outbound_worker",
            "status": "completed",
            "sent_count": limit_messages,
            "failed_count": 0,
            "selected_count": limit_messages,
        }


def test_orchestrator_triggers_due_payment_qr_mail_poll(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        now = utc_now()
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.PAYMENT_QR_SENT,
                payment_status="qr_sent",
                payment_qr_sent_at=now - timedelta(minutes=5),
                next_mail_poll_at=now - timedelta(seconds=1),
                mail_poll_strategy_json={"phase": "initial_delay"},
            )
        )
        session.commit()

        worker = OrchestratorWorker(db_session=session, settings=AppSettings(app_data_dir=tmp_path / "var"))
        mail_worker = _StubMailWorker()
        worker.mail_worker = mail_worker
        worker.intent_worker = _StubIdleWorker("intent_worker")
        worker.underwriting_worker = _StubIdleWorker("underwriting_worker")
        worker.wechat_outbound_worker = _StubIdleWorker("wechat_outbound_worker")
        worker.ocr_worker = None

        summary = worker.run_once(
            ocr_limit=10,
            limit_sessions=10,
            window_size=20,
            mail_max_results=25,
            limit_cases=5,
        )

        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["results"]["mail"]["status"] == "completed"
    assert mail_worker.call_count == 1
    assert refreshed_case is not None
    assert refreshed_case.next_mail_poll_at is not None
    assert _coerce_utc(refreshed_case.next_mail_poll_at) > now
    assert refreshed_case.mail_poll_strategy_json["phase"] == "progressive_60s"
    assert refreshed_case.mail_poll_strategy_json["current_interval_seconds"] == 60


def test_orchestrator_skips_payment_qr_mail_poll_until_due(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        now = utc_now()
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.PAYMENT_QR_SENT,
                payment_status="qr_sent",
                payment_qr_sent_at=now - timedelta(minutes=5),
                next_mail_poll_at=now + timedelta(minutes=1),
                mail_poll_strategy_json={"phase": "initial_delay"},
            )
        )
        session.commit()

        worker = OrchestratorWorker(db_session=session, settings=AppSettings(app_data_dir=tmp_path / "var"))
        mail_worker = _StubMailWorker()
        worker.mail_worker = mail_worker
        worker.intent_worker = _StubIdleWorker("intent_worker")
        worker.underwriting_worker = _StubIdleWorker("underwriting_worker")
        worker.wechat_outbound_worker = _StubIdleWorker("wechat_outbound_worker")
        worker.ocr_worker = None

        summary = worker.run_once(
            ocr_limit=10,
            limit_sessions=10,
            window_size=20,
            mail_max_results=25,
            limit_cases=5,
        )

        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["results"]["mail"]["status"] == "skipped"
    assert summary["results"]["mail"]["reason"] == "no_due_mail_cases"
    assert mail_worker.call_count == 0
    assert refreshed_case is not None
    assert _coerce_utc(refreshed_case.next_mail_poll_at) == now + timedelta(minutes=1)


def test_orchestrator_triggers_wechat_outbound_when_pending_queue_and_no_pending_events(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.AWAITING_PAYMENT,
                payment_status="pending",
                delivery_status="payment_qr_queued",
            )
        )
        session.add(
            OutboundMessage(
                id="outbound-1",
                session_id="wechat_desktop:testbot",
                case_id="case-1",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="支付二维码已生成",
                normalized_text="支付二维码已生成",
                send_status="pending",
            )
        )
        session.commit()

        worker = OrchestratorWorker(db_session=session, settings=AppSettings(app_data_dir=tmp_path / "var"))
        outbound_worker = _StubOutboundWorker()
        worker.mail_worker = _StubMailWorker()
        worker.intent_worker = _StubIdleWorker("intent_worker")
        worker.underwriting_worker = _StubIdleWorker("underwriting_worker")
        worker.wechat_outbound_worker = outbound_worker
        worker.ocr_worker = None

        summary = worker.run_once(
            ocr_limit=10,
            limit_sessions=10,
            window_size=20,
            mail_max_results=25,
            limit_cases=5,
        )

    assert summary["results"]["wechat_outbound"]["status"] == "completed"
    assert outbound_worker.call_count == 1
    assert "wechat_outbound" in summary["triggered_jobs"]


def test_orchestrator_skips_wechat_outbound_when_pending_events_exist(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            OutboundMessage(
                id="outbound-1",
                session_id="wechat_desktop:testbot",
                case_id=None,
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="支付二维码已生成",
                normalized_text="支付二维码已生成",
                send_status="pending",
            )
        )
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.AWAITING_PAYMENT,
            )
        )
        session.add(
            InboundEvent(
                id="evt-1",
                session_id="wechat_desktop:testbot",
                message_type=MessageType.TEXT,
                text_preview="客户又发了新消息",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "客户又发了新消息"},
            )
        )
        session.commit()

        worker = OrchestratorWorker(db_session=session, settings=AppSettings(app_data_dir=tmp_path / "var"))
        outbound_worker = _StubOutboundWorker()
        worker.mail_worker = _StubMailWorker()
        worker.intent_worker = _StubIdleWorker("intent_worker")
        worker.underwriting_worker = _StubIdleWorker("underwriting_worker")
        worker.wechat_outbound_worker = outbound_worker
        worker.ocr_worker = None

        summary = worker.run_once(
            ocr_limit=10,
            limit_sessions=10,
            window_size=20,
            mail_max_results=25,
            limit_cases=5,
        )

    assert summary["results"]["wechat_outbound"]["status"] == "skipped"
    assert summary["results"]["wechat_outbound"]["reason"] == "pending_events_present"
    assert outbound_worker.call_count == 0
