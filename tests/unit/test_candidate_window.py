from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, IssuanceCase, MediaAsset, OcrResult
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.candidate_window import CandidateWindowBuilder


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_candidate_window_treats_document_signal_as_llm_candidate_without_keywords(tmp_path: Path) -> None:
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

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert window.has_document_signal is True
    assert window.has_keyword_signal is False
    assert window.should_use_llm is True
    assert "document_signal" in window.trigger_reasons


def test_candidate_window_can_use_custom_keyword_signals(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="帮我办理",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "帮我办理", "window_index": 0},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(
            session,
            keyword_signals=("办理",),
        ).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert window.has_keyword_signal is True
    assert window.should_use_llm is True


def test_candidate_window_selects_oldest_pending_events_first(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        captured_base = datetime(2026, 4, 4, 0, 0, tzinfo=timezone.utc)
        for idx in range(3):
            session.add(
                InboundEvent(
                    id=f"evt-text-{idx}",
                    session_id="wechat_desktop:testbot",
                    captured_at=captured_base + timedelta(minutes=idx),
                    message_type="text",
                    text_preview=f"消息{idx}",
                    fingerprint=f"fp-{idx}",
                    processed_status=ProcessingStatus.PENDING,
                    raw_payload={"type": "text", "title": f"消息{idx}", "window_index": idx},
                )
            )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=2,
        )

    assert window is not None
    assert [event.id for event in window.events] == ["evt-text-0", "evt-text-1"]


def test_candidate_window_marks_image_only_pending_media_as_waiting_for_ocr(tmp_path: Path) -> None:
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

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert window.has_pending_ocr_media is True
    assert window.should_defer_until_ocr is True
    assert "awaiting_ocr" in window.trigger_reasons


def test_candidate_window_marks_payment_signal_for_llm_routing(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-pay-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="已支付，麻烦查保单",
                fingerprint="fp-pay-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "已支付，麻烦查保单", "window_index": 0},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert window.has_payment_signal is True
    assert "payment_signal" in window.trigger_reasons
    assert window.should_use_llm is True


def test_candidate_window_flags_multiple_open_cases(tmp_path: Path) -> None:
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
            IssuanceCase(
                id="case-2",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.AWAITING_PAYMENT,
            )
        )
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="已经付款了",
                fingerprint="fp-multi-open-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "已经付款了", "window_index": 0},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert window.open_case_count == 2
    assert window.has_multiple_open_cases is True
    assert "multiple_open_cases" in window.trigger_reasons


def test_candidate_window_includes_recent_processed_context_and_open_case_summary(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                accident_insurance_amount=200,
                accident_insurance_amount_source="default",
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
            )
        )
        session.add(
            InboundEvent(
                id="evt-processed-1",
                session_id="wechat_desktop:testbot",
                captured_at=datetime(2026, 4, 6, 10, 0, tzinfo=timezone.utc),
                message_type="text",
                text_preview="意外险也要",
                fingerprint="fp-processed-1",
                processed_status=ProcessingStatus.COMPLETED,
                raw_payload={"type": "text", "title": "意外险也要", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-pending-1",
                session_id="wechat_desktop:testbot",
                captured_at=datetime(2026, 4, 6, 10, 1, tzinfo=timezone.utc),
                message_type="text",
                text_preview="300",
                fingerprint="fp-pending-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "300", "window_index": 1},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )

    assert window is not None
    assert [event.id for event in window.events] == ["evt-pending-1"]
    assert [event.id for event in window.recent_processed_events] == ["evt-processed-1"]
    assert window.recent_context_fragments == ["意外险也要"]
    assert window.open_case_summaries == [
        {
            "case_id": "case-1",
            "status": "collecting_materials",
            "customer_display_name": None,
            "accident_insurance_amount": 200,
            "accident_insurance_amount_source": "default",
            "required_fields_ready": False,
            "received_materials": ["id_card"],
            "missing_materials": ["vehicle_license"],
            "payment_qr_sent_at": None,
        }
    ]
