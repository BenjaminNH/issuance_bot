from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import MessageType
from issuance_bot.infra.db.models import OutboundMessage, utc_now


@dataclass(slots=True)
class OutboundRepository:
    db_session: Session

    def get_outbound_message(self, message_id: str) -> OutboundMessage | None:
        return self.db_session.get(OutboundMessage, message_id)

    def find_by_dedupe_key(self, *, session_id: str, dedupe_key: str) -> OutboundMessage | None:
        normalized_key = str(dedupe_key or "").strip()
        if not normalized_key:
            return None
        statement = (
            select(OutboundMessage)
            .where(
                OutboundMessage.session_id == session_id,
                OutboundMessage.dedupe_key == normalized_key,
            )
            .order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc())
        )
        return self.db_session.exec(statement).first()

    def create_outbound_message(
        self,
        *,
        message_id: str,
        session_id: str,
        case_id: str | None,
        channel: str,
        message_type: MessageType,
        text_preview: str | None,
        normalized_text: str | None,
        file_path: str | None,
        media_hash: str | None,
        mime_type: str | None,
        dedupe_key: str | None,
        send_status: str = "pending",
        raw_payload_json: dict[str, Any] | None = None,
        enqueued_at: datetime | None = None,
    ) -> OutboundMessage:
        now = utc_now()
        message = OutboundMessage(
            id=message_id,
            session_id=session_id,
            case_id=case_id,
            channel=channel,
            message_type=message_type,
            text_preview=text_preview,
            normalized_text=normalized_text,
            file_path=file_path,
            media_hash=media_hash,
            mime_type=mime_type,
            dedupe_key=str(dedupe_key).strip() if dedupe_key is not None else None,
            send_status=send_status,
            send_attempts=0,
            enqueued_at=enqueued_at or now,
            raw_payload_json=dict(raw_payload_json) if raw_payload_json is not None else None,
            created_at=now,
            updated_at=now,
        )
        self.db_session.add(message)
        return message

    def list_pending_messages(
        self,
        *,
        limit: int,
        channel: str | None = None,
        statuses: tuple[str, ...] = ("pending",),
    ) -> list[OutboundMessage]:
        statement = select(OutboundMessage).where(OutboundMessage.send_status.in_(statuses))
        if channel is not None:
            statement = statement.where(OutboundMessage.channel == channel)
        statement = statement.order_by(OutboundMessage.enqueued_at, OutboundMessage.id).limit(limit)
        return list(self.db_session.exec(statement))

    def list_recent_messages_for_session(
        self,
        *,
        session_id: str,
        limit: int,
        statuses: tuple[str, ...] | None = None,
        include_observed: bool = True,
    ) -> list[OutboundMessage]:
        statement = select(OutboundMessage).where(OutboundMessage.session_id == session_id)
        if statuses:
            statement = statement.where(OutboundMessage.send_status.in_(statuses))
        if not include_observed:
            statement = statement.where(OutboundMessage.observed_in_chat_at.is_(None))
        statement = statement.order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc()).limit(limit)
        return list(self.db_session.exec(statement))

    def mark_sending(self, message: OutboundMessage) -> None:
        message.send_status = "sending"
        message.send_attempts = int(message.send_attempts or 0) + 1
        message.updated_at = utc_now()
        self.db_session.add(message)

    def mark_sent(
        self,
        message: OutboundMessage,
        *,
        sent_at: datetime | None = None,
        raw_payload_json: dict[str, Any] | None = None,
    ) -> None:
        message.send_status = "sent"
        message.sent_at = sent_at or utc_now()
        message.last_error_summary = None
        if raw_payload_json is not None:
            message.raw_payload_json = dict(raw_payload_json)
        message.updated_at = utc_now()
        self.db_session.add(message)

    def mark_failed(self, message: OutboundMessage, *, error_summary: str | None) -> None:
        message.send_status = "failed"
        message.last_error_summary = str(error_summary or "").strip() or None
        message.updated_at = utc_now()
        self.db_session.add(message)

    def mark_observed_in_chat(
        self,
        message: OutboundMessage,
        *,
        observed_at: datetime | None = None,
    ) -> None:
        message.send_status = "observed_in_chat"
        message.observed_in_chat_at = observed_at or utc_now()
        message.updated_at = utc_now()
        self.db_session.add(message)

