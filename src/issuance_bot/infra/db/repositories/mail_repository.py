from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import ProcessingStatus
from issuance_bot.infra.db.models import MailAttachment, MailMessage, utc_now


class MailRepository:
    def __init__(self, db_session: Session) -> None:
        self.db_session = db_session

    def get_message(self, message_id: str) -> MailMessage | None:
        return self.db_session.exec(select(MailMessage).where(MailMessage.id == message_id)).first()

    def create_message(
        self,
        *,
        message_id: str,
        thread_id: str | None,
        subject: str | None,
        sender_address: str | None,
        recipient_address: str | None,
        snippet: str | None,
        message_dir: str,
        raw_message_path: str,
        body_text_path: str | None,
        received_at: datetime | None,
        attachment_count: int,
        processed_status: ProcessingStatus = ProcessingStatus.COMPLETED,
        case_id: str | None = None,
    ) -> MailMessage:
        message = MailMessage(
            id=message_id,
            thread_id=thread_id,
            case_id=case_id,
            subject=subject,
            sender_address=sender_address,
            recipient_address=recipient_address,
            snippet=snippet,
            message_dir=message_dir,
            raw_message_path=raw_message_path,
            body_text_path=body_text_path,
            received_at=received_at,
            attachment_count=attachment_count,
            processed_status=processed_status,
            updated_at=utc_now(),
        )
        self.db_session.add(message)
        return message

    def update_message(
        self,
        message: MailMessage,
        *,
        case_id: str | None = None,
        processed_status: ProcessingStatus | None = None,
        attachment_count: int | None = None,
    ) -> None:
        message.updated_at = utc_now()
        if case_id is not None:
            message.case_id = case_id
        if processed_status is not None:
            message.processed_status = processed_status
        if attachment_count is not None:
            message.attachment_count = attachment_count
        self.db_session.add(message)

    def get_attachment(self, attachment_id: str) -> MailAttachment | None:
        return self.db_session.exec(select(MailAttachment).where(MailAttachment.id == attachment_id)).first()

    def create_attachment(
        self,
        *,
        attachment_id: str,
        message_id: str,
        filename: str,
        file_path: str,
        mime_type: str | None,
        size_bytes: int,
        case_id: str | None = None,
    ) -> MailAttachment:
        attachment = MailAttachment(
            id=attachment_id,
            message_id=message_id,
            case_id=case_id,
            filename=filename,
            file_path=file_path,
            mime_type=mime_type,
            size_bytes=size_bytes,
        )
        self.db_session.add(attachment)
        return attachment

    def update_attachment(self, attachment: MailAttachment, *, case_id: str | None = None) -> None:
        if case_id is not None:
            attachment.case_id = case_id
        self.db_session.add(attachment)

