from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Column, Text
from sqlmodel import Field, SQLModel

from issuance_bot.domain.enums import CaseStatus, IntentType, MessageType, OcrStatus, ProcessingStatus


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ChatSession(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    session_name: str
    channel: str = Field(default="wechat_desktop", index=True)
    is_muted: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class InboundEvent(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    session_id: str = Field(index=True, foreign_key="chatsession.id")
    captured_at: datetime = Field(default_factory=utc_now, index=True)
    message_type: MessageType = Field(default=MessageType.UNKNOWN, index=True)
    text_preview: str | None = Field(default=None, sa_column=Column(Text))
    sender_name: str | None = None
    fingerprint: str = Field(index=True, unique=True)
    processed_status: ProcessingStatus = Field(default=ProcessingStatus.PENDING, index=True)
    raw_payload: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))


class MediaAsset(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    event_id: str = Field(index=True, foreign_key="inboundevent.id")
    session_id: str = Field(index=True, foreign_key="chatsession.id")
    file_path: str
    media_hash: str = Field(index=True)
    mime_type: str | None = None
    ocr_status: OcrStatus = Field(default=OcrStatus.PENDING, index=True)
    doc_type: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class OcrResult(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    media_id: str = Field(index=True, foreign_key="mediaasset.id")
    provider: str
    doc_type: str | None = None
    confidence: float | None = None
    fields_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    raw_result_path: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class IntentRun(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    session_id: str = Field(index=True, foreign_key="chatsession.id")
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    window_start: datetime = Field(index=True)
    window_end: datetime = Field(index=True)
    trigger_reason: str
    result_intent: IntentType = Field(default=IntentType.UNKNOWN, index=True)
    confidence: float | None = None
    prompt_excerpt: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utc_now)


class IssuanceCase(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    source_channel: str = Field(default="wechat_desktop", index=True)
    source_session_id: str = Field(index=True, foreign_key="chatsession.id")
    status: CaseStatus = Field(default=CaseStatus.NEW, index=True)
    carrier_code: str | None = Field(default=None, index=True)
    customer_display_name: str | None = None
    intent_confidence: float | None = None
    required_fields_ready: bool = False
    payment_status: str = "unknown"
    delivery_status: str = "pending"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class AuditLog(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    action_name: str = Field(index=True)
    level: str = Field(default="INFO", index=True)
    summary: str = Field(sa_column=Column(Text))
    payload_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utc_now, index=True)
