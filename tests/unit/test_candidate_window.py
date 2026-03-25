from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.domain.enums import OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, MediaAsset, OcrResult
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
