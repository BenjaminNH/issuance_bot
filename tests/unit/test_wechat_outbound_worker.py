from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.app.workers.wechat_outbound_worker import WeChatOutboundWorker
from issuance_bot.domain.enums import CaseStatus, MessageType
from issuance_bot.infra.db.models import ChatSession, IssuanceCase, OutboundMessage
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_wechat_outbound_worker_sends_pending_text_and_file(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot", channel="wechat_desktop"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.AWAITING_PAYMENT,
                payment_status="pending",
                delivery_status="payment_qr_queued",
            )
        )
        file_path = tmp_path / "payment-qr-share.png"
        file_path.write_bytes(b"fake-image")
        session.add(
            OutboundMessage(
                id="out-text",
                session_id="wechat_desktop:testbot",
                case_id="case-1",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="text message",
                normalized_text="text message",
                send_status="pending",
                raw_payload_json={"kind": "payment_qr_text"},
            )
        )
        session.add(
            OutboundMessage(
                id="out-file",
                session_id="wechat_desktop:testbot",
                case_id="case-1",
                channel="wechat_desktop",
                message_type=MessageType.IMAGE,
                file_path=str(file_path),
                media_hash="hash-1",
                mime_type="image/png",
                send_status="pending",
                raw_payload_json={"kind": "payment_qr_file"},
            )
        )
        session.commit()

        sent_texts: list[tuple[str, str]] = []
        sent_files: list[tuple[str, str]] = []
        clicked_sessions: list[str] = []

        class _FakeWeChatAdapter:
            def click_session(self, session_name: str) -> dict[str, object]:
                clicked_sessions.append(session_name)
                return {"success": True}

            def get_current_chat(self) -> dict[str, object]:
                return {"success": True, "chat_name": "testbot"}

            def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, object]:
                sent_texts.append((text, str(session_name)))
                return {"success": True}

            def send_file(self, file_path: str, *, session_name: str | None = None) -> dict[str, object]:
                sent_files.append((file_path, str(session_name)))
                return {"success": True}

        worker = WeChatOutboundWorker(
            db_session=session,
            settings=AppSettings(app_data_dir=tmp_path / "var"),
            channel_adapter=_FakeWeChatAdapter(),
        )
        summary = worker.run_once(limit_messages=10)

        refreshed_text = session.get(OutboundMessage, "out-text")
        refreshed_file = session.get(OutboundMessage, "out-file")
        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["selected_count"] == 2
    assert summary["sent_count"] == 2
    assert summary["failed_count"] == 0
    assert clicked_sessions == ["testbot", "testbot"]
    assert sent_texts == [("text message", "None")]
    assert sent_files == [(str(file_path), "None")]
    assert refreshed_text is not None
    assert refreshed_text.send_status == "sent"
    assert refreshed_text.sent_at is not None
    assert refreshed_text.send_attempts == 1
    assert refreshed_file is not None
    assert refreshed_file.send_status == "sent"
    assert refreshed_file.sent_at is not None
    assert refreshed_file.send_attempts == 1
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.PAYMENT_QR_SENT
    assert refreshed_case.payment_status == "qr_sent"
    assert refreshed_case.delivery_status == "payment_qr_delivered"
    assert refreshed_case.payment_qr_sent_at is not None
    assert refreshed_case.next_mail_poll_at is not None
    assert refreshed_case.mail_poll_strategy_json["mode"] == "progressive_after_payment_qr"


def test_wechat_outbound_worker_marks_failed_without_resolvable_session_name(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(
            OutboundMessage(
                id="out-missing-session",
                session_id="invalid-session-id",
                case_id="case-1",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="text message",
                normalized_text="text message",
                send_status="pending",
            )
        )
        session.commit()

        class _NeverCalledAdapter:
            def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, object]:
                raise AssertionError("send_text should not be called for missing session name")

            def send_file(self, file_path: str, *, session_name: str | None = None) -> dict[str, object]:
                raise AssertionError("send_file should not be called for missing session name")

        worker = WeChatOutboundWorker(
            db_session=session,
            settings=AppSettings(app_data_dir=tmp_path / "var"),
            channel_adapter=_NeverCalledAdapter(),
        )
        summary = worker.run_once(limit_messages=10)
        refreshed = session.get(OutboundMessage, "out-missing-session")

    assert summary["selected_count"] == 1
    assert summary["sent_count"] == 0
    assert summary["failed_count"] == 1
    assert refreshed is not None
    assert refreshed.send_status == "failed"
    assert refreshed.last_error_summary == "missing_session_name"


def test_wechat_outbound_worker_marks_failed_when_adapter_send_fails(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot", channel="wechat_desktop"))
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
                id="out-text-fail",
                session_id="wechat_desktop:testbot",
                case_id="case-1",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="text message",
                normalized_text="text message",
                send_status="pending",
                raw_payload_json={"kind": "payment_qr_text"},
            )
        )
        session.commit()

        class _FailingAdapter:
            def click_session(self, session_name: str) -> dict[str, object]:
                return {"success": True}

            def get_current_chat(self) -> dict[str, object]:
                return {"success": True, "chat_name": "testbot"}

            def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, object]:
                return {"success": False, "error": "mock_send_failed"}

            def send_file(self, file_path: str, *, session_name: str | None = None) -> dict[str, object]:
                return {"success": False, "error": "mock_send_failed"}

        worker = WeChatOutboundWorker(
            db_session=session,
            settings=AppSettings(app_data_dir=tmp_path / "var"),
            channel_adapter=_FailingAdapter(),
        )
        summary = worker.run_once(limit_messages=10)
        refreshed = session.get(OutboundMessage, "out-text-fail")
        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["selected_count"] == 1
    assert summary["sent_count"] == 0
    assert summary["failed_count"] == 1
    assert refreshed is not None
    assert refreshed.send_status == "failed"
    assert refreshed.send_attempts == 1
    assert refreshed.last_error_summary == "mock_send_failed"
    assert refreshed_case is not None
    assert refreshed_case.status == CaseStatus.AWAITING_PAYMENT
    assert refreshed_case.delivery_status == "payment_qr_queued"


def test_wechat_outbound_worker_marks_failed_when_session_verification_mismatches(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot", channel="wechat_desktop"))
        session.add(
            OutboundMessage(
                id="out-session-mismatch",
                session_id="wechat_desktop:testbot",
                case_id=None,
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="text message",
                normalized_text="text message",
                send_status="pending",
            )
        )
        session.commit()

        class _MismatchAdapter:
            def click_session(self, session_name: str) -> dict[str, object]:
                return {"success": True}

            def get_current_chat(self) -> dict[str, object]:
                return {"success": True, "chat_name": "other-group"}

            def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, object]:
                raise AssertionError("send_text should not be called when current chat mismatches")

        worker = WeChatOutboundWorker(
            db_session=session,
            settings=AppSettings(app_data_dir=tmp_path / "var"),
            channel_adapter=_MismatchAdapter(),
        )
        summary = worker.run_once(limit_messages=10)
        refreshed = session.get(OutboundMessage, "out-session-mismatch")

    assert summary["selected_count"] == 1
    assert summary["failed_count"] == 1
    assert refreshed is not None
    assert refreshed.send_status == "failed"
    assert refreshed.last_error_summary == "session_mismatch:other-group"
