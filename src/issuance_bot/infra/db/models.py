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


class OutboundMessage(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    session_id: str = Field(index=True, foreign_key="chatsession.id")
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    channel: str = Field(default="wechat_desktop", index=True)
    message_type: MessageType = Field(default=MessageType.UNKNOWN, index=True)
    text_preview: str | None = Field(default=None, sa_column=Column(Text))
    normalized_text: str | None = Field(default=None, sa_column=Column(Text))
    file_path: str | None = None
    media_hash: str | None = Field(default=None, index=True)
    mime_type: str | None = None
    dedupe_key: str | None = Field(default=None, index=True)
    send_status: str = Field(default="pending", index=True)
    send_attempts: int = 0
    last_error_summary: str | None = Field(default=None, sa_column=Column(Text))
    enqueued_at: datetime = Field(default_factory=utc_now, index=True)
    sent_at: datetime | None = Field(default=None, index=True)
    observed_in_chat_at: datetime | None = Field(default=None, index=True)
    raw_payload_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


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


class MailMessage(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    thread_id: str | None = Field(default=None, index=True)
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    subject: str | None = None
    sender_address: str | None = None
    recipient_address: str | None = None
    snippet: str | None = Field(default=None, sa_column=Column(Text))
    message_dir: str
    raw_message_path: str
    body_text_path: str | None = None
    received_at: datetime | None = Field(default=None, index=True)
    attachment_count: int = 0
    processed_status: ProcessingStatus = Field(default=ProcessingStatus.PENDING, index=True)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MailAttachment(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    message_id: str = Field(index=True, foreign_key="mailmessage.id")
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    filename: str
    file_path: str
    mime_type: str | None = None
    size_bytes: int = 0
    processed_status: ProcessingStatus = Field(default=ProcessingStatus.PENDING, index=True)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class IntentRun(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    session_id: str = Field(index=True, foreign_key="chatsession.id")
    case_id: str | None = Field(default=None, index=True, foreign_key="issuancecase.id")
    window_start: datetime = Field(index=True)
    window_end: datetime = Field(index=True)
    trigger_reason: str
    result_intent: IntentType = Field(default=IntentType.UNKNOWN, index=True)
    execution_status: str = Field(default="completed", index=True)
    window_action: str = Field(default="process", index=True)
    episode_count: int = 1
    used_rule_fallback: bool = False
    confidence: float | None = None
    prompt_excerpt: str | None = Field(default=None, sa_column=Column(Text))
    llm_error: str | None = Field(default=None, sa_column=Column(Text))
    analyzed_event_ids_json: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    consumed_event_ids_json: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    analysis_summary_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    fallback_preview_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class IssuanceCase(SQLModel, table=True):
    id: str = Field(primary_key=True, max_length=128)
    source_channel: str = Field(default="wechat_desktop", index=True)
    source_session_id: str = Field(index=True, foreign_key="chatsession.id")
    insurance_product_line: str = Field(default="motorcycle", index=True)
    status: CaseStatus = Field(default=CaseStatus.NEW, index=True)
    carrier_code: str | None = Field(default=None, index=True)
    customer_display_name: str | None = None
    intent_confidence: float | None = None
    accident_insurance_amount: int = 200
    accident_insurance_amount_source: str = "default"
    required_fields_ready: bool = False
    required_materials_json: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    required_material_specs_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    received_materials_json: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    missing_materials_json: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    missing_material_specs_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    vehicle_profile_json: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    extracted_fields_json: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    field_sources_json: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    payment_status: str = "unknown"
    delivery_status: str = "pending"
    payment_qr_sent_at: datetime | None = Field(default=None, index=True)
    next_mail_poll_at: datetime | None = Field(default=None, index=True)
    mail_poll_strategy_json: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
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


class WorkerHeartbeat(SQLModel, table=True):
    worker_key: str = Field(primary_key=True, max_length=128)
    worker_type: str = Field(index=True)
    host_name: str = Field(index=True)
    run_id: str = Field(index=True)
    status: str = Field(default="starting", index=True)
    current_stage: str | None = None
    current_object_id: str | None = None
    last_seen_at: datetime = Field(default_factory=utc_now, index=True)
    last_success_at: datetime | None = Field(default=None, index=True)
    last_error_at: datetime | None = Field(default=None, index=True)
    last_error_summary: str | None = Field(default=None, sa_column=Column(Text))
    backlog_count: int = 0
    processed_count: int = 0
    diagnostics_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
