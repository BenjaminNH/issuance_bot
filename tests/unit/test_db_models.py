from __future__ import annotations

from issuance_bot.domain.enums import CaseStatus, MessageType
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase


def test_inbound_event_defaults_are_stable() -> None:
    event = InboundEvent(
        id="evt_1",
        session_id="session_1",
        fingerprint="fp_1",
        message_type=MessageType.TEXT,
    )

    assert event.message_type == MessageType.TEXT
    assert event.processed_status == "pending"


def test_case_defaults_match_design() -> None:
    case = IssuanceCase(
        id="case_1",
        source_session_id="session_1",
    )

    assert case.status == CaseStatus.NEW
    assert case.insurance_product_line == "motorcycle"
    assert case.accident_insurance_amount == 200
    assert case.accident_insurance_amount_source == "default"
    assert case.required_materials_json == []
    assert case.missing_materials_json == []
    assert case.payment_status == "unknown"
