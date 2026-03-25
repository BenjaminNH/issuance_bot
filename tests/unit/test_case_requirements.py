from __future__ import annotations

from issuance_bot.domain.enums import MessageType
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OcrResult
from issuance_bot.services.case_requirements import CaseRequirementsBuilder, CaseRequirementsConfig


def _event(event_id: str, title: str, *, message_type: MessageType = MessageType.TEXT) -> InboundEvent:
    return InboundEvent(
        id=event_id,
        session_id="wechat_desktop:testbot",
        message_type=message_type,
        fingerprint=f"fp-{event_id}",
        text_preview=title if message_type == MessageType.TEXT else None,
        raw_payload={"title": title},
    )


def test_case_requirements_default_accident_amount_and_missing_vehicle_license() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "图片", message_type=MessageType.IMAGE)],
        ocr_results=[
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        ],
    )

    assert summary.customer_display_name == "刘湘林"
    assert summary.insurance_product_line == "motorcycle"
    assert summary.accident_insurance_amount == 200
    assert summary.accident_insurance_amount_source == "default"
    assert summary.required_fields_ready is False
    assert summary.received_materials == ["id_card"]
    assert summary.missing_materials == ["vehicle_license"]


def test_case_requirements_marks_ready_and_uses_explicit_chat_amount() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "意外险100")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(id="ocr-2", media_id="media-2", provider="tencent_ocr", doc_type="vehicle_license", fields_json={}),
        ],
    )

    assert summary.accident_insurance_amount == 100
    assert summary.accident_insurance_amount_source == "chat_explicit"
    assert summary.required_fields_ready is True
    assert summary.missing_materials == []


def test_case_requirements_marks_explicit_200_as_chat_source() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="意外险还是200",
                fingerprint="fp-text-1",
            )
        ],
        ocr_results=[],
    )

    assert summary.accident_insurance_amount == 200
    assert summary.accident_insurance_amount_source == "chat_explicit"


def test_case_requirements_uses_configured_default_amount_and_generic_explicit_values() -> None:
    builder = CaseRequirementsBuilder(
        config=CaseRequirementsConfig(
            insurance_product_line="motorcycle",
            default_accident_insurance_amount=300,
        )
    )

    default_summary = builder.build(
        events=[_event("evt-1", "资料发你了")],
        ocr_results=[],
    )
    explicit_summary = builder.build(
        events=[_event("evt-2", "意外险 400")],
        ocr_results=[],
    )

    assert default_summary.accident_insurance_amount == 300
    assert default_summary.accident_insurance_amount_source == "default"
    assert explicit_summary.accident_insurance_amount == 400
    assert explicit_summary.accident_insurance_amount_source == "chat_explicit"


def test_case_requirements_uses_configured_required_materials() -> None:
    builder = CaseRequirementsBuilder(
        config=CaseRequirementsConfig(
            insurance_product_line="motorcycle",
            default_accident_insurance_amount=200,
            required_materials=("id_card",),
        )
    )

    summary = builder.build(
        events=[_event("evt-1", "资料发你了")],
        ocr_results=[],
    )

    assert summary.required_materials == ["id_card"]
    assert summary.missing_materials == ["id_card"]


def test_case_requirements_merges_existing_case_materials_and_amount() -> None:
    builder = CaseRequirementsBuilder()
    existing_case = IssuanceCase(
        id="case-1",
        source_session_id="wechat_desktop:testbot",
        received_materials_json=["id_card"],
        missing_materials_json=["vehicle_license"],
        accident_insurance_amount=100,
        accident_insurance_amount_source="chat_explicit",
        extracted_fields_json={"id_card": {"Name": "刘湘林"}},
        field_sources_json={"material:id_card": "ocr"},
    )

    summary = builder.build(
        events=[_event("evt-1", "补充行驶证")],
        ocr_results=[
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={"PlateNo": "粤B12345"},
            )
        ],
        existing_case=existing_case,
    )

    assert summary.accident_insurance_amount == 100
    assert summary.accident_insurance_amount_source == "chat_explicit"
    assert summary.required_fields_ready is True
    assert summary.received_materials == ["id_card", "vehicle_license"]
    assert summary.missing_materials == []
    assert summary.extracted_fields["id_card"]["Name"] == "刘湘林"
    assert summary.extracted_fields["vehicle_license"]["PlateNo"] == "粤B12345"
