from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.domain.enums import CaseStatus, IntentType, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, IssuanceCase, MediaAsset, OcrResult, IntentRun
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.intent_llm_evaluator import (
    AmountSemantics,
    CaseBindingHint,
    IntentConsumeStrategy,
    IntentEpisodeEvaluation,
    IntentLlmEvaluation,
    LlmContractError,
    NeedMoreContext,
    PaymentSignal,
    PartyHint,
)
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


class _RetryingContractEvaluator:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def evaluate(self, window: object, *, repair_feedback: dict[str, object] | None = None) -> object:
        self.calls.append({"window": window, "repair_feedback": repair_feedback})
        if len(self.calls) == 1:
            raise LlmContractError(
                message="LLM response contract violation (missing top-level keys: ['payment_signal'])",
                missing_top_level_keys=["payment_signal"],
                missing_nested_keys={"consume_strategy": ["event_ids"]},
            )
        return IntentLlmEvaluation(
            window_action="process",
            intent=IntentType.NEW_ISSUANCE_REQUEST,
            intent_confidence=0.94,
            trigger_reason="repair_retry_success",
            customer_display_name="刘湘林",
            consume_strategy=IntentConsumeStrategy(mode="all_primary_pending"),
            case_binding=CaseBindingHint(mode="create_new_case", reason="repaired payload"),
            amount_semantics=AmountSemantics(kind="none"),
            payment_signal=PaymentSignal(kind="none", confidence=0.0),
            party_hints=[],
            needs_more_context=NeedMoreContext(required=False, min_additional_messages=0, reason=None),
            episode_count=1,
            episodes=[],
        )


class _AlwaysBrokenContractEvaluator:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def evaluate(self, window: object, *, repair_feedback: dict[str, object] | None = None) -> object:
        self.calls.append({"window": window, "repair_feedback": repair_feedback})
        raise LlmContractError(
            message="LLM response contract violation (missing top-level keys: ['payment_signal'])",
            missing_top_level_keys=["payment_signal"],
            missing_nested_keys={"consume_strategy": ["event_ids"]},
        )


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
    assert summary["llm_diagnostics"] == {
        "llm_used": True,
        "provider": "_ExplodingEvaluator",
        "retry_count": 0,
        "repair_attempted": False,
        "repair_succeeded": False,
        "contract_violation": False,
        "missing_top_level_keys": [],
        "missing_nested_keys": {},
    }
    assert intent_run.result_intent == IntentType.UNKNOWN
    assert intent_run.execution_status == "llm_confirmation_required"
    assert intent_run.used_rule_fallback is False
    assert "openrouter timeout" in str(intent_run.llm_error)
    assert intent_run.fallback_preview_json == summary["fallback_preview"]
    assert intent_run.analysis_summary_json == {"llm_diagnostics": summary["llm_diagnostics"]}
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.PENDING


def test_intent_rule_engine_retries_contract_violation_once_before_succeeding(tmp_path: Path) -> None:
    evaluator = _RetryingContractEvaluator()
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

        engine = IntentRuleEngine(session, llm_evaluator=evaluator)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        intent_run = session.exec(select(IntentRun)).one()

    assert summary["status"] == "processed"
    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert summary["llm_diagnostics"] == {
        "llm_used": True,
        "provider": "_RetryingContractEvaluator",
        "retry_count": 1,
        "repair_attempted": True,
        "repair_succeeded": True,
        "contract_violation": True,
        "missing_top_level_keys": ["payment_signal"],
        "missing_nested_keys": {"consume_strategy": ["event_ids"]},
    }
    assert len(evaluator.calls) == 2
    assert evaluator.calls[0]["repair_feedback"] is None
    assert evaluator.calls[1]["repair_feedback"] == {
        "missing_top_level_keys": ["payment_signal"],
        "missing_nested_keys": {"consume_strategy": ["event_ids"]},
    }
    assert intent_run.analysis_summary_json is not None
    assert intent_run.analysis_summary_json["llm_diagnostics"] == summary["llm_diagnostics"]


def test_intent_rule_engine_stops_after_contract_retry_failure_without_crashing(tmp_path: Path) -> None:
    evaluator = _AlwaysBrokenContractEvaluator()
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

        engine = IntentRuleEngine(session, llm_evaluator=evaluator)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-img-1")

    assert summary["status"] == "llm_confirmation_required"
    assert "llm_contract_violation_after_retry" in str(summary["llm_error"])
    assert summary["llm_diagnostics"] == {
        "llm_used": True,
        "provider": "_AlwaysBrokenContractEvaluator",
        "retry_count": 1,
        "repair_attempted": True,
        "repair_succeeded": False,
        "contract_violation": True,
        "missing_top_level_keys": ["payment_signal"],
        "missing_nested_keys": {"consume_strategy": ["event_ids"]},
    }
    assert len(evaluator.calls) == 2
    assert intent_run.execution_status == "llm_confirmation_required"
    assert "llm_contract_violation_after_retry" in str(intent_run.llm_error)
    assert intent_run.analysis_summary_json == {"llm_diagnostics": summary["llm_diagnostics"]}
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


class _WaitMoreEvaluator:
    def evaluate(self, window: object) -> IntentLlmEvaluation:
        return IntentLlmEvaluation(
            window_action="wait_more",
            intent=IntentType.UNKNOWN,
            intent_confidence=0.42,
            trigger_reason="llm_wait_more",
            consume_strategy=IntentConsumeStrategy(mode="none"),
            case_binding=CaseBindingHint(mode="ambiguous", reason="need more context"),
            amount_semantics=AmountSemantics(kind="none"),
            payment_signal=PaymentSignal(kind="none", confidence=0.01),
            party_hints=[],
            needs_more_context=NeedMoreContext(required=True, min_additional_messages=1, reason="need one more message"),
            episode_count=0,
            episodes=[],
        )


class _SplitEvaluator:
    def evaluate(self, window: object) -> IntentLlmEvaluation:
        return IntentLlmEvaluation(
            window_action="split_required",
            intent=IntentType.NEW_ISSUANCE_REQUEST,
            intent_confidence=0.93,
            trigger_reason="llm_split_required",
            customer_display_name="张三",
            consume_strategy=IntentConsumeStrategy(mode="through_event_id", through_event_id="evt-split-1"),
            case_binding=CaseBindingHint(mode="create_new_case", reason="only the first episode is safe"),
            amount_semantics=AmountSemantics(kind="none"),
            payment_signal=PaymentSignal(kind="none", confidence=0.01),
            party_hints=[PartyHint(role="insured_person", name="张三", confidence=0.8, source_text="保险出张三")],
            needs_more_context=NeedMoreContext(required=False, min_additional_messages=0, reason=None),
            episode_count=2,
            episodes=[
                IntentEpisodeEvaluation(
                    start_index=0,
                    end_index=0,
                    intent=IntentType.NEW_ISSUANCE_REQUEST,
                    confidence=0.93,
                    case_binding=CaseBindingHint(mode="create_new_case", reason="first episode"),
                    amount_semantics=AmountSemantics(kind="none"),
                    payment_signal=PaymentSignal(kind="none", confidence=0.01),
                    party_hints=[PartyHint(role="insured_person", name="张三", confidence=0.8, source_text="保险出张三")],
                    customer_display_name="张三",
                ),
                IntentEpisodeEvaluation(
                    start_index=1,
                    end_index=1,
                    intent=IntentType.NEW_ISSUANCE_REQUEST,
                    confidence=0.72,
                    case_binding=CaseBindingHint(mode="create_new_case", reason="later episode"),
                    amount_semantics=AmountSemantics(kind="none"),
                    payment_signal=PaymentSignal(kind="none", confidence=0.01),
                    party_hints=[],
                    customer_display_name=None,
                ),
            ],
        )


class _BareAmountEvaluator:
    def evaluate(self, window: object) -> IntentLlmEvaluation:
        return IntentLlmEvaluation(
            window_action="process",
            intent=IntentType.SUPPLEMENTARY_MATERIAL,
            intent_confidence=0.91,
            trigger_reason="llm_amount_semantics",
            consume_strategy=IntentConsumeStrategy(mode="all_primary_pending"),
            case_binding=CaseBindingHint(mode="update_existing_case", reason="single open case amount update"),
            amount_semantics=AmountSemantics(
                kind="accident_addon",
                raw_amount=300,
                raw_text="300",
                amount_confidence=0.88,
            ),
            payment_signal=PaymentSignal(kind="none", confidence=0.01),
            party_hints=[],
            needs_more_context=NeedMoreContext(required=False, min_additional_messages=0, reason=None),
            episode_count=1,
            episodes=[],
        )


def test_intent_rule_engine_wait_more_keeps_pending_events_and_records_intent_run_context(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-wait-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="300",
                fingerprint="fp-wait-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "300", "window_index": 0},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session, llm_evaluator=_WaitMoreEvaluator())
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        inbound_event = session.get(InboundEvent, "evt-wait-1")

    assert summary["status"] == "waiting_more_context"
    assert summary["processed_event_count"] == 0
    assert intent_run.execution_status == "waiting_more_context"
    assert intent_run.window_action == "wait_more"
    assert intent_run.analyzed_event_ids_json == ["evt-wait-1"]
    assert intent_run.consumed_event_ids_json == []
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.PENDING


def test_intent_rule_engine_split_required_consumes_only_first_episode(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-split-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-split-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-split-1",
                event_id="evt-split-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card-1.jpg",
                media_hash="hash-split-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-split-1",
                media_id="media-split-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "张三"},
            )
        )
        session.add(
            InboundEvent(
                id="evt-split-2",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="还有一台",
                fingerprint="fp-split-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "还有一台", "window_index": 1},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session, llm_evaluator=_SplitEvaluator())
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        first_event = session.get(InboundEvent, "evt-split-1")
        second_event = session.get(InboundEvent, "evt-split-2")
        cases = list(session.exec(select(IssuanceCase)))

    assert summary["status"] == "processed_split"
    assert summary["processed_event_count"] == 1
    assert summary["remaining_event_count"] == 1
    assert summary["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert intent_run.execution_status == "split_required"
    assert intent_run.window_action == "split_required"
    assert intent_run.episode_count == 2
    assert intent_run.analyzed_event_ids_json == ["evt-split-1", "evt-split-2"]
    assert intent_run.consumed_event_ids_json == ["evt-split-1"]
    assert first_event is not None
    assert first_event.processed_status == ProcessingStatus.COMPLETED
    assert second_event is not None
    assert second_event.processed_status == ProcessingStatus.PENDING
    assert len(cases) == 1
    assert cases[0].customer_display_name == "张三"
    assert cases[0].extracted_fields_json["party_hints"]["mentions"][0]["name"] == "张三"


def test_intent_rule_engine_applies_llm_amount_semantics_for_bare_number_update(tmp_path: Path) -> None:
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
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
                extracted_fields_json={"contact_mobile": "13812345678"},
                field_sources_json={"contact_mobile": "chat_explicit"},
            )
        )
        session.add(
            InboundEvent(
                id="evt-bare-amount-processed",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="意外险也要",
                fingerprint="fp-bare-amount-processed",
                processed_status=ProcessingStatus.COMPLETED,
                raw_payload={"type": "text", "title": "意外险也要", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-bare-amount-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="300",
                fingerprint="fp-bare-amount-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "300", "window_index": 1},
            )
        )
        session.commit()

        engine = IntentRuleEngine(session, llm_evaluator=_BareAmountEvaluator())
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)
        refreshed_case = session.get(IssuanceCase, "case-1")
        intent_run = session.exec(select(IntentRun)).one()

    assert summary["status"] == "processed"
    assert summary["intent"] == IntentType.SUPPLEMENTARY_MATERIAL.value
    assert refreshed_case is not None
    assert refreshed_case.accident_insurance_amount == 300
    assert refreshed_case.accident_insurance_amount_source == "llm_accident_addon"
    assert refreshed_case.extracted_fields_json["premium_expression"]["expression_type"] == "accident_addon"
    assert intent_run.window_action == "process"
