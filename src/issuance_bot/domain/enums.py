from __future__ import annotations

from enum import StrEnum


class MessageType(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    TIMESTAMP = "timestamp"
    UNKNOWN = "unknown"


class ProcessingStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class OcrStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class CaseStatus(StrEnum):
    NEW = "new"
    COLLECTING_MATERIALS = "collecting_materials"
    INTENT_CONFIRMED = "intent_confirmed"
    DOCUMENT_PARSING = "document_parsing"
    AWAITING_REQUIRED_FIELDS = "awaiting_required_fields"
    READY_FOR_UNDERWRITING = "ready_for_underwriting"
    UNDERWRITING_IN_PROGRESS = "underwriting_in_progress"
    AWAITING_PAYMENT = "awaiting_payment"
    PAYMENT_QR_SENT = "payment_qr_sent"
    AWAITING_POLICY_EMAIL = "awaiting_policy_email"
    POLICY_UNPACKING = "policy_unpacking"
    DELIVERING_POLICY = "delivering_policy"
    COMPLETED = "completed"
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    FAILED = "failed"


class IntentType(StrEnum):
    NEW_ISSUANCE_REQUEST = "new_issuance_request"
    SUPPLEMENTARY_MATERIAL = "supplementary_material"
    PAYMENT_RELATED = "payment_related"
    STATUS_INQUIRY = "status_inquiry"
    CASUAL_CHAT = "casual_chat"
    UNKNOWN = "unknown"
