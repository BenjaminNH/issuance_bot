from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from sqlmodel import Session, select

from issuance_bot.app.workers.channel_worker import ChannelWorkerOutcome
from issuance_bot.domain.enums import MessageType, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, MediaAsset, OutboundMessage
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.channel_event_ingest import ChannelEventIngestService, build_event_fingerprint


class _FakeMediaAdapter:
    def __init__(self, *, image_paths: list[Path]) -> None:
        self.image_paths = image_paths
        self.download_calls: list[dict[str, object]] = []

    def find_image_items(self) -> dict[str, object]:
        return {
            "success": True,
            "images": [
                {"index": index, "click_x": 100 + index, "click_y": 200 + index, "title": "图片"}
                for index, _ in enumerate(self.image_paths)
            ],
        }

    def download_image(self, image_info: dict[str, object], filename: str | None = None) -> dict[str, object]:
        source_path = self.image_paths[int(image_info["index"])]
        self.download_calls.append({"image_info": image_info, "filename": filename})
        return {
            "success": True,
            "path": str(source_path),
            "filename": source_path.name,
            "size": source_path.stat().st_size,
        }


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def _build_outcome() -> ChannelWorkerOutcome:
    return ChannelWorkerOutcome(
        status="messages_detected",
        session_name="testbot",
        unread_count=2,
        window_size=10,
        new_messages=[
            {"type": "text", "title": "需要出单", "index": 0},
            {"type": "image", "title": "图片", "index": 1},
        ],
        current_messages=[
            {"type": "text", "title": "需要出单", "index": 0},
            {"type": "image", "title": "图片", "index": 1},
        ],
    )


def test_channel_event_ingest_persists_messages_and_media(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")
    media_adapter = _FakeMediaAdapter(image_paths=[image_path])

    with _build_session(tmp_path) as session:
        service = ChannelEventIngestService(session)

        summary = service.ingest_poll_outcome(_build_outcome(), media_adapter=media_adapter)

        assert summary.status == "ingested"
        assert summary.created_events == 2
        assert summary.created_media_assets == 1

        chat_session = session.exec(select(ChatSession)).one()
        events = list(session.exec(select(InboundEvent).order_by(InboundEvent.captured_at)))
        media_assets = list(session.exec(select(MediaAsset)))

    assert chat_session.id == "wechat_desktop:testbot"
    assert [event.message_type.value for event in events] == ["text", "image"]
    assert events[0].text_preview == "需要出单"
    assert events[1].raw_payload["title"] == "图片"
    assert len(media_assets) == 1
    assert media_assets[0].event_id == events[1].id
    assert media_adapter.download_calls and media_adapter.download_calls[0]["filename"]


def test_channel_event_ingest_skips_duplicate_window_reprocessing(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")
    media_adapter = _FakeMediaAdapter(image_paths=[image_path])

    with _build_session(tmp_path) as session:
        service = ChannelEventIngestService(session)
        first_summary = service.ingest_poll_outcome(_build_outcome(), media_adapter=media_adapter)
        second_summary = service.ingest_poll_outcome(_build_outcome(), media_adapter=media_adapter)

        events = list(session.exec(select(InboundEvent)))
        media_assets = list(session.exec(select(MediaAsset)))

    assert first_summary.created_events == 2
    assert second_summary.created_events == 0
    assert second_summary.skipped_events == 2
    assert len(events) == 2
    assert len(media_assets) == 1
    assert len(media_adapter.download_calls) == 1


def test_channel_event_ingest_advances_image_cursor_when_duplicate_image_is_skipped(tmp_path: Path) -> None:
    old_image = tmp_path / "old-image.jpg"
    old_image.write_bytes(b"old-image")
    new_image = tmp_path / "new-image.jpg"
    new_image.write_bytes(b"new-image")
    media_adapter = _FakeMediaAdapter(image_paths=[old_image, new_image])
    outcome = ChannelWorkerOutcome(
        status="messages_detected",
        session_name="testbot",
        unread_count=2,
        window_size=10,
        new_messages=[
            {"type": "image", "title": "图片", "index": 0},
            {"type": "image", "title": "图片", "index": 1},
        ],
        current_messages=[
            {"type": "image", "title": "图片", "index": 0},
            {"type": "image", "title": "图片", "index": 1},
        ],
    )

    with _build_session(tmp_path) as session:
        service = ChannelEventIngestService(session)
        existing_fingerprint = build_event_fingerprint(
            session_id="wechat_desktop:testbot",
            current_messages=outcome.current_messages,
            window_index=0,
            message=outcome.new_messages[0],
        )
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-existing-image",
                session_id="wechat_desktop:testbot",
                message_type=MessageType.IMAGE,
                fingerprint=existing_fingerprint,
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.commit()

        summary = service.ingest_poll_outcome(outcome, media_adapter=media_adapter)
        media_asset = session.exec(select(MediaAsset)).one()

    assert summary.created_events == 1
    assert media_adapter.download_calls[0]["image_info"]["index"] == 1
    assert media_asset.file_path.endswith("new-image.jpg")


def test_channel_event_ingest_load_recent_window_orders_messages_within_same_batch(tmp_path: Path) -> None:
    captured_at = datetime(2026, 3, 24, 15, 30, tzinfo=timezone.utc)

    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-b",
                session_id="wechat_desktop:testbot",
                captured_at=captured_at,
                message_type=MessageType.TEXT,
                text_preview="第二条",
                fingerprint="fp-b",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "第二条", "window_index": 1},
            )
        )
        session.add(
            InboundEvent(
                id="evt-a",
                session_id="wechat_desktop:testbot",
                captured_at=captured_at,
                message_type=MessageType.TEXT,
                text_preview="第一条",
                fingerprint="fp-a",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "第一条", "window_index": 0},
            )
        )
        session.commit()

        service = ChannelEventIngestService(session)
        recent_window = service.load_recent_window(session_name="testbot", limit=10)

    assert [message["title"] for message in recent_window] == ["第一条", "第二条"]


def test_channel_event_ingest_corrects_real_image_extension_before_media_record(tmp_path: Path) -> None:
    fake_jpg_path = tmp_path / "captured-image.jpg"
    Image.new("RGB", (4, 4), color="red").save(fake_jpg_path, format="PNG")
    media_adapter = _FakeMediaAdapter(image_paths=[fake_jpg_path])

    with _build_session(tmp_path) as session:
        service = ChannelEventIngestService(session)
        summary = service.ingest_poll_outcome(_build_outcome(), media_adapter=media_adapter)
        media_asset = session.exec(select(MediaAsset)).one()

    assert summary.created_media_assets == 1
    assert media_asset.file_path.endswith(".png")
    assert media_asset.mime_type == "image/png"


def test_channel_event_ingest_marks_outbound_text_as_observed_without_creating_inbound_event(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            OutboundMessage(
                id="outbound-text-1",
                session_id="wechat_desktop:testbot",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="支付二维码已生成，请在时效内扫码支付。",
                normalized_text="支付二维码已生成，请在时效内扫码支付。",
                send_status="sent",
                sent_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

        service = ChannelEventIngestService(session)
        outcome = ChannelWorkerOutcome(
            status="messages_detected",
            session_name="testbot",
            unread_count=1,
            window_size=10,
            new_messages=[{"type": "text", "title": "支付二维码已生成，请在时效内扫码支付。", "index": 0}],
            current_messages=[{"type": "text", "title": "支付二维码已生成，请在时效内扫码支付。", "index": 0}],
        )
        summary = service.ingest_poll_outcome(outcome)

        inbound_events = list(session.exec(select(InboundEvent)))
        outbound = session.get(OutboundMessage, "outbound-text-1")

    assert summary.created_events == 0
    assert summary.skipped_events == 1
    assert len(inbound_events) == 0
    assert outbound is not None
    assert outbound.send_status == "observed_in_chat"
    assert outbound.observed_in_chat_at is not None


def test_channel_event_ingest_marks_outbound_image_as_observed_by_media_hash(tmp_path: Path) -> None:
    image_path = tmp_path / "outbound-image.jpg"
    image_path.write_bytes(b"outbound-image-binary")
    media_adapter = _FakeMediaAdapter(image_paths=[image_path])

    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            OutboundMessage(
                id="outbound-image-1",
                session_id="wechat_desktop:testbot",
                channel="wechat_desktop",
                message_type=MessageType.IMAGE,
                file_path=str(image_path),
                media_hash="5177b5ae73af7f01fc0bbb5045785c1d",
                send_status="sent",
                sent_at=datetime(2026, 3, 24, 15, 30, tzinfo=timezone.utc),
            )
        )
        session.commit()

        service = ChannelEventIngestService(session)
        outcome = ChannelWorkerOutcome(
            status="messages_detected",
            session_name="testbot",
            unread_count=1,
            window_size=10,
            new_messages=[{"type": "image", "title": "图片", "index": 0}],
            current_messages=[{"type": "image", "title": "图片", "index": 0}],
        )
        summary = service.ingest_poll_outcome(outcome, media_adapter=media_adapter)

        inbound_events = list(session.exec(select(InboundEvent)))
        media_assets = list(session.exec(select(MediaAsset)))
        outbound = session.get(OutboundMessage, "outbound-image-1")

    assert summary.created_events == 0
    assert summary.created_media_assets == 0
    assert summary.skipped_events == 1
    assert len(inbound_events) == 0
    assert len(media_assets) == 0
    assert outbound is not None
    assert outbound.send_status == "observed_in_chat"
    assert outbound.observed_in_chat_at is not None
    assert len(media_adapter.download_calls) == 1


def test_channel_event_ingest_keeps_unmatched_text_as_inbound_event(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            OutboundMessage(
                id="outbound-text-miss",
                session_id="wechat_desktop:testbot",
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview="支付二维码已生成，请在时效内扫码支付。",
                normalized_text="支付二维码已生成，请在时效内扫码支付。",
                send_status="sent",
                sent_at=datetime(2026, 3, 24, 15, 30, tzinfo=timezone.utc),
            )
        )
        session.commit()

        service = ChannelEventIngestService(session)
        outcome = ChannelWorkerOutcome(
            status="messages_detected",
            session_name="testbot",
            unread_count=1,
            window_size=10,
            new_messages=[{"type": "text", "title": "客户补充了新车架号", "index": 0}],
            current_messages=[{"type": "text", "title": "客户补充了新车架号", "index": 0}],
        )
        summary = service.ingest_poll_outcome(outcome)

        inbound_events = list(session.exec(select(InboundEvent)))
        outbound = session.get(OutboundMessage, "outbound-text-miss")

    assert summary.created_events == 1
    assert summary.skipped_events == 0
    assert len(inbound_events) == 1
    assert inbound_events[0].text_preview == "客户补充了新车架号"
    assert outbound is not None
    assert outbound.send_status == "sent"
    assert outbound.observed_in_chat_at is None
