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
    assert summary.required_material_specs[1]["operator"] == "one_of"
    assert summary.missing_material_specs[0]["missing_material_options"] == [
        "vehicle_license",
        "vehicle_certificate",
    ]


def test_case_requirements_marks_ready_and_uses_explicit_chat_amount() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "意外险100，电话13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(id="ocr-2", media_id="media-2", provider="tencent_ocr", doc_type="vehicle_license", fields_json={}),
        ],
    )

    assert summary.accident_insurance_amount == 100
    assert summary.accident_insurance_amount_source == "chat_explicit"
    assert summary.required_fields_ready is True
    assert summary.missing_materials == []
    assert summary.vehicle_profile["registration_state"] == "registered"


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
        extracted_fields_json={"id_card": {"Name": "刘湘林"}, "contact_mobile": "13812345678"},
        field_sources_json={"material:id_card": "ocr", "contact_mobile": "chat_explicit"},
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
    assert summary.vehicle_profile["vehicle_doc_type"] == "vehicle_license"
    assert summary.vehicle_profile["registration_state"] == "registered"


def test_case_requirements_requires_mobile_for_site_ready() -> None:
    builder = CaseRequirementsBuilder()

    summary_without_mobile = builder.build(
        events=[_event("evt-1", "资料齐了")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(id="ocr-2", media_id="media-2", provider="tencent_ocr", doc_type="vehicle_license", fields_json={}),
        ],
    )
    summary_with_mobile = builder.build(
        events=[_event("evt-2", "手机号 13900001111")],
        ocr_results=[
            OcrResult(id="ocr-3", media_id="media-3", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(id="ocr-4", media_id="media-4", provider="tencent_ocr", doc_type="vehicle_license", fields_json={}),
        ],
    )

    assert summary_without_mobile.material_requirements_ready is True
    assert summary_without_mobile.required_fields_ready is False
    assert summary_without_mobile.contact_mobile is None
    assert summary_with_mobile.material_requirements_ready is True
    assert summary_with_mobile.required_fields_ready is True
    assert summary_with_mobile.contact_mobile == "13900001111"


def test_case_requirements_vehicle_certificate_satisfies_vehicle_identity_requirement() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "手机号 13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="baidu_ocr",
                doc_type="vehicle_certificate",
                fields_json={
                    "CarModel": "JH10000DT-2",
                    "VinNo": "LTUT46WD8T1002029",
                    "EngineNo": "MTDX126ATA0108",
                    "FuelType": "电",
                    "ManufactureDate": "2026-03-11",
                },
            ),
        ],
    )

    assert summary.material_requirements_ready is True
    assert summary.required_fields_ready is True
    assert summary.missing_materials == []
    assert summary.vehicle_profile["vehicle_doc_type"] == "vehicle_certificate"
    assert summary.vehicle_profile["registration_state"] == "unregistered"
    assert summary.vehicle_profile["fuel_type"] == "electric"
    assert summary.vehicle_profile["vin"] == "LTUT46WD8T1002029"


def test_case_requirements_extracts_light_motorcycle_from_vehicle_model() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "手机号 13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={
                    "VehicleType": "爱玛AM800DQT-14G电动两轮轻便摩托车",
                    "PlateNo": "湘L34368",
                },
            ),
        ],
    )

    assert summary.vehicle_profile["vehicle_class"] == "light_motorcycle"
    assert summary.vehicle_profile["license_category_code"] == "M22"
    assert summary.vehicle_profile["license_category_label"] == "M22轻便二轮摩托车"
    assert summary.vehicle_profile["vehicle_class_source"] == "ocr_explicit"


def test_case_requirements_prefers_explicit_license_category_for_motorcycle_class() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "手机号 13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={
                    "LicenseCategory": "M21普通二轮摩托车",
                    "VehicleType": "某某电动两轮轻便摩托车",
                },
            ),
        ],
    )

    assert summary.vehicle_profile["vehicle_class"] == "ordinary_motorcycle"
    assert summary.vehicle_profile["license_category_code"] == "M21"
    assert summary.vehicle_profile["license_category_label"] == "M21普通二轮摩托车"
    assert summary.vehicle_profile["vehicle_class_source"] == "ocr_explicit"


def test_case_requirements_motorcycle_class_prefers_explicit_vehicle_type_fields() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "手机号 13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={
                    "VehicleType": "M21普通二轮摩托车",
                    "CarModel": "爱玛AM800DQT-14G电动两轮轻便摩托车",
                },
            ),
        ],
    )

    assert summary.vehicle_profile["vehicle_class"] == "ordinary_motorcycle"
    assert summary.vehicle_profile["license_category_code"] == "M21"
    assert summary.vehicle_profile["license_category_display"] == "普通二轮摩托车"
    assert summary.vehicle_profile["vehicle_class_source"] == "ocr_explicit"


def test_case_requirements_motorcycle_class_infers_from_vehicle_model_when_explicit_missing() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "手机号 13812345678")],
        ocr_results=[
            OcrResult(id="ocr-1", media_id="media-1", provider="tencent_ocr", doc_type="id_card", fields_json={}),
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="baidu_ocr",
                doc_type="vehicle_certificate",
                fields_json={
                    "CarModel": "爱玛AM800DQT-14G电动两轮轻便摩托车",
                    "VinNo": "LTUT46WD8T1002029",
                },
            ),
        ],
    )

    assert summary.vehicle_profile["vehicle_class"] == "light_motorcycle"
    assert summary.vehicle_profile["license_category_code"] == "M22"
    assert summary.vehicle_profile["license_category_display"] == "轻便二轮摩托车"
    assert summary.vehicle_profile["vehicle_class_source"] == "inferred_vehicle_model"


def test_case_requirements_resolves_total_quote_from_catalog() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[_event("evt-1", "出456，电话13812345678")],
        ocr_results=[],
    )

    assert summary.accident_insurance_amount == 300
    assert summary.accident_insurance_amount_source == "chat_total_quote_catalog"
    assert summary.extracted_fields["premium_expression"]["expression_type"] == "total_quote"


def test_case_requirements_extracts_party_hints_for_future_multi_party_extension() -> None:
    builder = CaseRequirementsBuilder()

    summary = builder.build(
        events=[
            _event("evt-1", "保险出张三"),
            _event("evt-2", "车主李四"),
            _event("evt-3", "被保险人王五"),
        ],
        ocr_results=[],
    )

    mentions = summary.extracted_fields["party_hints"]["mentions"]
    assert {"role": "insured_person", "name": "张三", "source": "chat_text", "text": "保险出张三"} in mentions
    assert {"role": "vehicle_owner", "name": "李四", "source": "chat_text", "text": "车主李四"} in mentions
    assert {"role": "insured_person", "name": "王五", "source": "chat_text", "text": "被保险人王五"} in mentions
