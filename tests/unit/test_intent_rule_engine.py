from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.domain.enums import CaseStatus, IntentType, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, IssuanceCase, MediaAsset, OcrResult, IntentRun
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.intent_rule_engine import IntentRuleEngine


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_intent_rule_engine_creates_new_case_for_new_issuance_request(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        issuance_case = session.exec(select(IssuanceCase)).one()
        inbound_event = session.get(InboundEvent, "evt-img-1")

    assert summary["status"] == "processed"
    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert intent_run.result_intent == IntentType.NEW_ISSUANCE_REQUEST
    assert intent_run.execution_status == "completed"
    assert intent_run.used_rule_fallback is False
    assert intent_run.llm_error is None
    assert issuance_case.status == CaseStatus.COLLECTING_MATERIALS
    assert issuance_case.insurance_product_line == "motorcycle"
    assert issuance_case.customer_display_name == "刘湘林"
    assert issuance_case.accident_insurance_amount == 200
    assert issuance_case.accident_insurance_amount_source == "default"
    assert issuance_case.required_fields_ready is False
    assert issuance_case.received_materials_json == ["id_card"]
    assert issuance_case.missing_materials_json == ["vehicle_license"]
    assert issuance_case.required_material_specs_json[1]["operator"] == "one_of"
    assert issuance_case.missing_material_specs_json[0]["missing_material_options"] == [
        "vehicle_license",
        "vehicle_certificate",
    ]
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.COMPLETED


def test_intent_rule_engine_marks_case_ready_when_id_and_vehicle_license_are_present(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="意外险100",
                fingerprint="fp-text-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "意外险100", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-2",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="手机号13812345678",
                fingerprint="fp-text-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "手机号13812345678", "window_index": 1},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 2},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-2",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 3},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            MediaAsset(
                id="media-2",
                event_id="evt-img-2",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/vehicle-license.jpg",
                media_hash="hash-2",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="vehicle_license",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.add(
            OcrResult(
                id="ocr-2",
                media_id="media-2",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={"PlateNo": "粤B12345"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        issuance_case = session.exec(select(IssuanceCase)).one()

    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert issuance_case.status == CaseStatus.READY_FOR_UNDERWRITING
    assert issuance_case.required_fields_ready is True
    assert issuance_case.insurance_product_line == "motorcycle"
    assert issuance_case.accident_insurance_amount == 100
    assert issuance_case.accident_insurance_amount_source == "chat_explicit"
    assert issuance_case.received_materials_json == ["id_card", "vehicle_license"]
    assert issuance_case.missing_materials_json == []
    assert issuance_case.vehicle_profile_json["registration_state"] == "registered"


def test_intent_rule_engine_marks_case_ready_when_id_and_vehicle_certificate_are_present(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="手机号13812345678",
                fingerprint="fp-text-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "手机号13812345678", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 1},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-2",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 2},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            MediaAsset(
                id="media-2",
                event_id="evt-img-2",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/vehicle-certificate.jpg",
                media_hash="hash-2",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="vehicle_certificate",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.add(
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
                },
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        issuance_case = session.exec(select(IssuanceCase)).one()

    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert issuance_case.status == CaseStatus.READY_FOR_UNDERWRITING
    assert issuance_case.required_fields_ready is True
    assert issuance_case.received_materials_json == ["id_card", "vehicle_certificate"]
    assert issuance_case.missing_materials_json == []
    assert issuance_case.vehicle_profile_json["vehicle_doc_type"] == "vehicle_certificate"
    assert issuance_case.vehicle_profile_json["registration_state"] == "unregistered"
    assert issuance_case.vehicle_profile_json["fuel_type"] == "electric"


def test_intent_rule_engine_uses_existing_case_for_supplementary_material(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
                accident_insurance_amount=100,
                accident_insurance_amount_source="chat_explicit",
                extracted_fields_json={"id_card": {"Name": "刘湘林"}, "contact_mobile": "13812345678"},
                field_sources_json={"material:id_card": "ocr", "contact_mobile": "chat_explicit"},
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="补一下资料",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "补一下资料", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 1},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/vehicle-license.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="vehicle_license",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="vehicle_license",
                fields_json={"PlateNo": "粤B12345"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        cases = list(session.exec(select(IssuanceCase)))

    assert summary["intent"] == IntentType.SUPPLEMENTARY_MATERIAL.value
    assert intent_run.case_id == "case-1"
    assert intent_run.execution_status == "completed"
    assert len(cases) == 1
    assert cases[0].status == CaseStatus.READY_FOR_UNDERWRITING
    assert cases[0].insurance_product_line == "motorcycle"
    assert cases[0].required_fields_ready is True
    assert cases[0].received_materials_json == ["id_card", "vehicle_license"]
    assert cases[0].missing_materials_json == []
    assert cases[0].accident_insurance_amount == 100
    assert cases[0].accident_insurance_amount_source == "chat_explicit"
    assert cases[0].vehicle_profile_json["vehicle_doc_type"] == "vehicle_license"


def test_intent_rule_engine_uses_configured_default_amount_and_product_line(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        settings = AppSettings(app_data_dir=tmp_path / "var", insurance_product_line="motorcycle", default_accident_insurance_amount=300)
        engine = IntentRuleEngine(session, settings=settings)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        issuance_case = session.exec(select(IssuanceCase)).one()

    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert issuance_case.insurance_product_line == "motorcycle"
    assert issuance_case.accident_insurance_amount == 300
    assert issuance_case.accident_insurance_amount_source == "default"


def test_intent_rule_engine_marks_casual_chat_without_creating_case(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="哈哈哈哈",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "哈哈哈哈", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        cases = list(session.exec(select(IssuanceCase)))
        inbound_event = session.get(InboundEvent, "evt-text-1")

    assert summary["intent"] == IntentType.CASUAL_CHAT.value
    assert intent_run.result_intent == IntentType.CASUAL_CHAT
    assert intent_run.execution_status == "completed"
    assert cases == []
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.COMPLETED


class _ExplodingEvaluator:
    def evaluate(self, window: object) -> object:
        raise RuntimeError("openrouter timeout")


def test_intent_rule_engine_requires_confirmation_before_rule_fallback(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session, llm_evaluator=_ExplodingEvaluator())
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-img-1")

    assert summary["status"] == "llm_confirmation_required"
    assert summary["fallback_preview"]["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert "openrouter timeout" in summary["llm_error"]
    assert intent_run.result_intent == IntentType.UNKNOWN
    assert intent_run.execution_status == "llm_confirmation_required"
    assert intent_run.used_rule_fallback is False
    assert "openrouter timeout" in str(intent_run.llm_error)
    assert intent_run.fallback_preview_json == summary["fallback_preview"]
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.PENDING


def test_intent_rule_engine_can_fallback_to_rules_after_explicit_confirmation(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(
            session,
            llm_evaluator=_ExplodingEvaluator(),
            allow_rule_fallback_on_llm_error=True,
        )
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

    assert summary["status"] == "processed_with_rule_fallback"
    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value

    with _build_session(tmp_path) as verification_session:
        intent_run = verification_session.exec(select(IntentRun)).one()

    assert intent_run.execution_status == "rule_fallback"
    assert intent_run.used_rule_fallback is True
    assert "openrouter timeout" in str(intent_run.llm_error)
    assert intent_run.fallback_preview_json is not None


def test_intent_rule_engine_waits_for_ocr_before_consuming_image_only_window(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.PENDING,
                doc_type=None,
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-img-1")
        cases = list(session.exec(select(IssuanceCase)))

    assert summary["status"] == "awaiting_ocr"
    assert intent_run.execution_status == "awaiting_ocr"
    assert intent_run.result_intent == IntentType.UNKNOWN
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.PENDING
    assert cases == []


def test_intent_rule_engine_updates_existing_case_amount_from_addon_override(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card", "vehicle_license"],
                missing_materials_json=[],
                extracted_fields_json={"contact_mobile": "13812345678"},
                field_sources_json={"contact_mobile": "chat_explicit"},
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="加300",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "加300", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["intent"] == IntentType.SUPPLEMENTARY_MATERIAL.value
    assert refreshed_case is not None
    assert refreshed_case.accident_insurance_amount == 300
    assert refreshed_case.accident_insurance_amount_source == "chat_explicit"
    assert refreshed_case.status == CaseStatus.READY_FOR_UNDERWRITING


def test_intent_rule_engine_updates_existing_case_amount_from_total_quote_catalog(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card", "vehicle_license"],
                missing_materials_json=[],
                extracted_fields_json={"contact_mobile": "13812345678"},
                field_sources_json={"contact_mobile": "chat_explicit"},
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="出456",
                fingerprint="fp-total-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "出456", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["intent"] == IntentType.SUPPLEMENTARY_MATERIAL.value
    assert refreshed_case is not None
    assert refreshed_case.accident_insurance_amount == 300
    assert refreshed_case.accident_insurance_amount_source == "chat_total_quote_catalog"
    assert refreshed_case.status == CaseStatus.READY_FOR_UNDERWRITING


def test_intent_rule_engine_detects_payment_related_text_for_open_case(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.PAYMENT_QR_SENT,
                required_fields_ready=True,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card", "vehicle_license"],
                missing_materials_json=[],
            )
        )
        session.add(
            InboundEvent(
                id="evt-pay-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="已经付款了，麻烦查一下",
                fingerprint="fp-pay-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "已经付款了，麻烦查一下", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()

    assert summary["intent"] == IntentType.PAYMENT_RELATED.value
    assert intent_run.case_id == "case-1"
    assert intent_run.result_intent == IntentType.PAYMENT_RELATED


def test_intent_rule_engine_treats_payment_stage_screenshot_as_payment_related(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.PAYMENT_QR_SENT,
                required_fields_ready=True,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card", "vehicle_license"],
                missing_materials_json=[],
            )
        )
        session.add(
            InboundEvent(
                id="evt-pay-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-pay-img-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-pay-img-1",
                event_id="evt-pay-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/pay-proof.jpg",
                media_hash="hash-pay-img-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="other",
            )
        )
        session.add(
            OcrResult(
                id="ocr-pay-img-1",
                media_id="media-pay-img-1",
                provider="tencent_ocr",
                doc_type="other",
                fields_json={"text": "微信支付 付款成功 交易单号 123"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

    assert summary["intent"] == IntentType.PAYMENT_RELATED.value


def test_intent_rule_engine_creates_new_case_when_open_case_has_explicit_new_start_signal(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
                extracted_fields_json={"contact_mobile": "13812345678"},
                field_sources_json={"contact_mobile": "chat_explicit"},
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="再出一单，这台车单独走",
                fingerprint="fp-open-new-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "再出一单，这台车单独走", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-open-new-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 1},
            )
        )
        session.add(
            MediaAsset(
                id="media-open-new-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card-new.jpg",
                media_hash="hash-open-new-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-open-new-1",
                media_id="media-open-new-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "新客户"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        cases = list(session.exec(select(IssuanceCase)))
        old_case = session.get(IssuanceCase, "case-1")
        new_case = session.get(IssuanceCase, str(summary["case_id"]))

    assert summary["status"] == "processed"
    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert summary["case_id"] != "case-1"
    assert intent_run.result_intent == IntentType.NEW_ISSUANCE_REQUEST
    assert intent_run.case_id == summary["case_id"]
    assert len(cases) == 2
    assert old_case is not None
    assert old_case.received_materials_json == ["id_card"]
    assert new_case is not None
    assert new_case.customer_display_name == "新客户"


def test_intent_rule_engine_requires_confirmation_for_ambiguous_open_case_material(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
                extracted_fields_json={"contact_mobile": "13812345678"},
                field_sources_json={"contact_mobile": "chat_explicit"},
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
            )
        )
        session.add(
            InboundEvent(
                id="evt-ambiguous-img",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-ambiguous-img",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-ambiguous-img",
                event_id="evt-ambiguous-img",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card-duplicate.jpg",
                media_hash="hash-ambiguous-img",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-ambiguous-img",
                media_id="media-ambiguous-img",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-ambiguous-img")
        refreshed_case = session.get(IssuanceCase, "case-1")

    assert summary["status"] == "open_case_confirmation_required"
    assert summary["intent"] == IntentType.UNKNOWN.value
    assert intent_run.execution_status == "open_case_confirmation_required"
    assert intent_run.result_intent == IntentType.UNKNOWN
    assert intent_run.case_id == "case-1"
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.PENDING
    assert refreshed_case is not None
    assert refreshed_case.received_materials_json == ["id_card"]


def test_intent_rule_engine_blocks_silent_binding_when_multiple_open_cases_exist(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.PAYMENT_QR_SENT,
                required_fields_ready=True,
                received_materials_json=["id_card", "vehicle_license"],
                missing_materials_json=[],
            )
        )
        session.add(
            IssuanceCase(
                id="case-2",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
            )
        )
        session.add(
            InboundEvent(
                id="evt-multi-open-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="已经付款了，查一下",
                fingerprint="fp-multi-open-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "已经付款了，查一下", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-multi-open-1")

    assert summary["status"] == "open_case_ambiguous"
    assert summary["intent"] == IntentType.UNKNOWN.value
    assert summary["fallback_preview"]["candidate_case_ids"] == ["case-2", "case-1"]
    assert intent_run.execution_status == "open_case_ambiguous"
    assert intent_run.case_id is None
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.COMPLETED
