from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.domain.enums import MessageType
from issuance_bot.infra.db.models import ChatSession, OutboundMessage
from issuance_bot.infra.db.repositories.outbound_repository import OutboundRepository
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_outbound_repository_create_and_find_dedupe_key(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.commit()
        repository = OutboundRepository(session)

        created = repository.create_outbound_message(
            message_id="out_1",
            session_id="wechat_desktop:testbot",
            case_id="case_1",
            channel="wechat_desktop",
            message_type=MessageType.TEXT,
            text_preview="支付二维码已生成",
            normalized_text="支付二维码已生成",
            file_path=None,
            media_hash=None,
            mime_type=None,
            dedupe_key="case_1:payment_qr",
            raw_payload_json={"kind": "payment_qr"},
        )
        session.commit()

        resolved = repository.find_by_dedupe_key(
            session_id="wechat_desktop:testbot",
            dedupe_key="case_1:payment_qr",
        )

    assert created.id == "out_1"
    assert resolved is not None
    assert resolved.id == "out_1"
    assert resolved.send_status == "pending"


def test_outbound_repository_mark_state_transitions(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.commit()
        repository = OutboundRepository(session)
        message = repository.create_outbound_message(
            message_id="out_1",
            session_id="wechat_desktop:testbot",
            case_id="case_1",
            channel="wechat_desktop",
            message_type=MessageType.IMAGE,
            text_preview=None,
            normalized_text=None,
            file_path="var/diagnostics/payment-qr-share.png",
            media_hash="hash-1",
            mime_type="image/png",
            dedupe_key="case_1:payment_qr",
            raw_payload_json={"kind": "payment_qr_share_image"},
        )

        repository.mark_sending(message)
        repository.mark_failed(message, error_summary="window not focused")
        repository.mark_sending(message)
        repository.mark_sent(message, raw_payload_json={"provider": "wechat_desktop"})
        repository.mark_observed_in_chat(message)
        session.commit()

        refreshed = repository.get_outbound_message("out_1")

    assert refreshed is not None
    assert refreshed.send_attempts == 2
    assert refreshed.send_status == "observed_in_chat"
    assert refreshed.sent_at is not None
    assert refreshed.observed_in_chat_at is not None
    assert refreshed.last_error_summary is None
    assert refreshed.raw_payload_json == {"provider": "wechat_desktop"}


def test_outbound_repository_lists_pending_and_recent_messages(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.commit()
        repository = OutboundRepository(session)

        pending = repository.create_outbound_message(
            message_id="out_pending",
            session_id="wechat_desktop:testbot",
            case_id=None,
            channel="wechat_desktop",
            message_type=MessageType.TEXT,
            text_preview="hello",
            normalized_text="hello",
            file_path=None,
            media_hash=None,
            mime_type=None,
            dedupe_key=None,
            raw_payload_json=None,
        )
        sent = repository.create_outbound_message(
            message_id="out_sent",
            session_id="wechat_desktop:testbot",
            case_id=None,
            channel="wechat_desktop",
            message_type=MessageType.FILE,
            text_preview=None,
            normalized_text=None,
            file_path="var/policy.pdf",
            media_hash="file-hash",
            mime_type="application/pdf",
            dedupe_key="policy:1",
            raw_payload_json=None,
        )
        repository.mark_sent(sent)
        session.commit()

        pending_messages = repository.list_pending_messages(limit=10)
        recent_unobserved = repository.list_recent_messages_for_session(
            session_id="wechat_desktop:testbot",
            limit=10,
            include_observed=False,
        )

        repository.mark_observed_in_chat(pending)
        session.commit()
        pending_after_observed = repository.list_pending_messages(limit=10)
        pending_ids = [message.id for message in pending_messages]
        recent_ids = {message.id for message in recent_unobserved}
        pending_after_observed_ids = [message.id for message in pending_after_observed]

    assert pending_ids == ["out_pending"]
    assert recent_ids == {"out_pending", "out_sent"}
    assert pending_after_observed_ids == []


def test_outbound_model_table_is_available_after_init_db(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        message = session.get(OutboundMessage, "missing")
    assert message is None
