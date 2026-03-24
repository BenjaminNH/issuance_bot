from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import MessageType, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, MediaAsset


@dataclass(slots=True)
class ChannelEventRepository:
    db_session: Session

    def get_or_create_chat_session(
        self,
        *,
        session_id: str,
        session_name: str,
        channel: str,
        captured_at: datetime,
    ) -> ChatSession:
        chat_session = self.db_session.get(ChatSession, session_id)
        if chat_session is None:
            chat_session = ChatSession(
                id=session_id,
                session_name=session_name,
                channel=channel,
                updated_at=captured_at,
            )
        else:
            chat_session.session_name = session_name
            chat_session.channel = channel
            chat_session.updated_at = captured_at
        self.db_session.add(chat_session)
        return chat_session

    def touch_chat_session_updated_at(self, session_id: str, *, captured_at: datetime) -> None:
        chat_session = self.db_session.get(ChatSession, session_id)
        if chat_session is None:
            return
        chat_session.updated_at = captured_at
        self.db_session.add(chat_session)

    def find_event_by_fingerprint(self, fingerprint: str) -> InboundEvent | None:
        statement = select(InboundEvent).where(InboundEvent.fingerprint == fingerprint)
        return self.db_session.exec(statement).first()

    def create_inbound_event(
        self,
        *,
        event_id: str,
        session_id: str,
        captured_at: datetime,
        message_type: MessageType,
        text_preview: str | None,
        sender_name: str | None,
        fingerprint: str,
        raw_payload: dict[str, Any],
        processed_status: ProcessingStatus = ProcessingStatus.PENDING,
    ) -> InboundEvent:
        event = InboundEvent(
            id=event_id,
            session_id=session_id,
            captured_at=captured_at,
            message_type=message_type,
            text_preview=text_preview,
            sender_name=sender_name,
            fingerprint=fingerprint,
            processed_status=processed_status,
            raw_payload=raw_payload,
        )
        self.db_session.add(event)
        return event

    def list_recent_messages(self, *, session_id: str, limit: int) -> list[dict[str, Any]]:
        statement = (
            select(InboundEvent)
            .where(InboundEvent.session_id == session_id)
            .order_by(InboundEvent.captured_at.desc())
            .limit(limit)
        )
        events = list(self.db_session.exec(statement))
        events.sort(
            key=lambda event: (
                event.captured_at,
                int((event.raw_payload or {}).get("window_index", 0) or 0),
                event.id,
            )
        )

        recent_messages: list[dict[str, Any]] = []
        for event in events:
            raw_payload = event.raw_payload or {}
            recent_messages.append(
                {
                    "type": raw_payload.get("type") or event.message_type.value,
                    "title": raw_payload.get("title") or event.text_preview or "",
                    "index": raw_payload.get("window_index"),
                }
            )
        return recent_messages

    def find_media_by_hash(self, *, session_id: str, media_hash: str) -> MediaAsset | None:
        statement = select(MediaAsset).where(
            MediaAsset.session_id == session_id,
            MediaAsset.media_hash == media_hash,
        )
        return self.db_session.exec(statement).first()

    def create_media_asset(
        self,
        *,
        media_id: str,
        event_id: str,
        session_id: str,
        file_path: str,
        media_hash: str,
        mime_type: str | None,
        doc_type: str | None = None,
        ocr_status: OcrStatus = OcrStatus.PENDING,
    ) -> MediaAsset:
        media_asset = MediaAsset(
            id=media_id,
            event_id=event_id,
            session_id=session_id,
            file_path=file_path,
            media_hash=media_hash,
            mime_type=mime_type,
            doc_type=doc_type,
            ocr_status=ocr_status,
        )
        self.db_session.add(media_asset)
        return media_asset
