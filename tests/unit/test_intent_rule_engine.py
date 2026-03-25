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
    assert issuance_case.status == CaseStatus.COLLECTING_MATERIALS
    assert issuance_case.customer_display_name == "刘湘林"
    assert inbound_event is not None
    assert inbound_event.processed_status == ProcessingStatus.COMPLETED


def test_intent_rule_engine_uses_existing_case_for_supplementary_material(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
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
        session.commit()

        engine = IntentRuleEngine(session)
        summary = engine.process_session(session_id="wechat_desktop:testbot", window_size=20)

        intent_run = session.exec(select(IntentRun)).one()
        cases = list(session.exec(select(IssuanceCase)))

    assert summary["intent"] == IntentType.SUPPLEMENTARY_MATERIAL.value
    assert intent_run.case_id == "case-1"
    assert len(cases) == 1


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

        intent_runs = list(session.exec(select(IntentRun)))
        inbound_event = session.get(InboundEvent, "evt-img-1")

    assert summary["status"] == "llm_confirmation_required"
    assert summary["fallback_preview"]["intent"] == IntentType.NEW_ISSUANCE_REQUEST.value
    assert "openrouter timeout" in summary["llm_error"]
    assert intent_runs == []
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
