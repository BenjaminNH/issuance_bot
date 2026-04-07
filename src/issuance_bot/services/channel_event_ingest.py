from __future__ import annotations

import hashlib
import json
import mimetypes
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from issuance_bot.domain.enums import MessageType
from issuance_bot.infra.db.models import utc_now
from issuance_bot.infra.db.repositories import ChannelEventRepository, OutboundRepository

if TYPE_CHECKING:
    from issuance_bot.app.workers.channel_worker import ChannelWorkerOutcome
    from issuance_bot.infra.db.models import OutboundMessage


DEFAULT_CHANNEL = "wechat_desktop"


class ChannelMediaAdapterProtocol(Protocol):
    def find_image_items(self) -> dict[str, object]: ...
    def download_image(self, image_info: dict[str, object], filename: str | None = None) -> dict[str, object]: ...


@dataclass(slots=True)
class ChannelEventIngestSummary:
    status: str
    session_id: str
    created_events: int = 0
    skipped_events: int = 0
    created_media_assets: int = 0

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def build_session_id(*, channel: str, session_name: str) -> str:
    return f"{channel}:{session_name}"


def build_window_signature(messages: list[dict[str, Any]]) -> str:
    payload = [
        {
            "type": str(message.get("type", MessageType.UNKNOWN.value)),
            "title": str(message.get("title", "")),
        }
        for message in messages
    ]
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()


def build_event_fingerprint(
    *,
    session_id: str,
    current_messages: list[dict[str, Any]],
    window_index: int,
    message: dict[str, Any],
) -> str:
    payload = {
        "session_id": session_id,
        "window_signature": build_window_signature(current_messages),
        "window_index": window_index,
        "type": str(message.get("type", MessageType.UNKNOWN.value)),
        "title": str(message.get("title", "")),
    }
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _coerce_message_type(message_type: str | None) -> MessageType:
    try:
        return MessageType(message_type or MessageType.UNKNOWN.value)
    except ValueError:
        return MessageType.UNKNOWN


def _infer_subtype(message: dict[str, Any]) -> str | None:
    if str(message.get("type")) == MessageType.TEXT.value and str(message.get("title", "")).strip() == "动画表情":
        return "animated_emoji"
    return None


def _message_payload(
    *,
    message: dict[str, Any],
    outcome: ChannelWorkerOutcome,
    window_index: int,
    window_signature: str,
) -> dict[str, Any]:
    payload = dict(message)
    payload["session_name"] = outcome.session_name
    payload["unread_count"] = outcome.unread_count
    payload["window_size"] = outcome.window_size
    payload["window_index"] = window_index
    payload["window_signature"] = window_signature
    subtype = _infer_subtype(message)
    if subtype:
        payload["subtype"] = subtype
    return payload


def _message_text_preview(message_type: MessageType, title: str) -> str | None:
    if message_type == MessageType.IMAGE:
        return None
    return title or None


def _stable_event_id(fingerprint: str) -> str:
    return f"evt_{fingerprint[:24]}"


def _stable_media_id(event_id: str, media_hash: str) -> str:
    encoded = f"{event_id}|{media_hash}".encode("utf-8")
    return f"media_{hashlib.sha1(encoded).hexdigest()[:24]}"


def _calculate_media_hash(file_path: Path) -> str:
    return hashlib.md5(file_path.read_bytes()).hexdigest()


def _image_filename(*, session_name: str, captured_at: datetime, sequence: int, source_path: Path | None = None) -> str:
    extension = source_path.suffix if source_path is not None and source_path.suffix else ".jpg"
    safe_session = "".join(char if char.isalnum() or char in ("-", "_") else "-" for char in session_name).strip("-")
    if not safe_session:
        safe_session = "wechat-session"
    timestamp = captured_at.strftime("%Y%m%d-%H%M%S")
    return f"{safe_session}-{timestamp}-img{sequence:03d}{extension}"


def _normalize_downloaded_image_path(file_path: Path) -> Path:
    try:
        from PIL import Image
    except Exception:
        return file_path

    try:
        with Image.open(file_path) as image:
            detected_suffix = {
                "JPEG": ".jpg",
                "PNG": ".png",
                "GIF": ".gif",
                "BMP": ".bmp",
                "WEBP": ".webp",
            }.get((image.format or "").upper())
    except Exception:
        return file_path

    if not detected_suffix or file_path.suffix.lower() == detected_suffix:
        return file_path

    normalized_path = file_path.with_suffix(detected_suffix)
    if normalized_path.exists() and normalized_path != file_path:
        normalized_path.unlink()
    return file_path.rename(normalized_path)


@dataclass(slots=True)
class ChannelEventIngestService:
    db_session: Any
    channel: str = DEFAULT_CHANNEL
    repository: ChannelEventRepository = field(init=False)
    outbound_repository: OutboundRepository = field(init=False)

    def __post_init__(self) -> None:
        self.repository = ChannelEventRepository(self.db_session)
        self.outbound_repository = OutboundRepository(self.db_session)

    def load_recent_window(self, *, session_name: str, limit: int) -> list[dict[str, Any]]:
        session_id = build_session_id(channel=self.channel, session_name=session_name)
        return self.repository.list_recent_messages(session_id=session_id, limit=limit)

    def ingest_poll_outcome(
        self,
        outcome: "ChannelWorkerOutcome",
        *,
        media_adapter: ChannelMediaAdapterProtocol | None = None,
    ) -> ChannelEventIngestSummary:
        session_id = build_session_id(channel=self.channel, session_name=outcome.session_name)
        if outcome.status != "messages_detected" or not outcome.new_messages:
            return ChannelEventIngestSummary(status="noop", session_id=session_id)

        captured_at = utc_now()
        self.repository.get_or_create_chat_session(
            session_id=session_id,
            session_name=outcome.session_name,
            channel=self.channel,
            captured_at=captured_at,
        )

        summary = ChannelEventIngestSummary(status="ingested", session_id=session_id)
        pending_outbound = self.outbound_repository.list_recent_messages_for_session(
            session_id=session_id,
            limit=max(20, len(outcome.new_messages) * 8),
            statuses=("sent", "sending"),
            include_observed=False,
        )
        consumed_outbound_ids: set[str] = set()
        current_messages = list(outcome.current_messages)
        window_signature = build_window_signature(current_messages)
        start_index = max(len(current_messages) - len(outcome.new_messages), 0)

        image_messages = [
            message
            for message in outcome.new_messages
            if _coerce_message_type(str(message.get("type"))) == MessageType.IMAGE
        ]
        visible_images: list[dict[str, object]] = []
        if image_messages and media_adapter is not None:
            image_result = media_adapter.find_image_items()
            if image_result.get("success"):
                all_images = list(image_result.get("images", []))
                visible_images = all_images[-len(image_messages) :] if all_images else []

        image_cursor = 0
        for offset, message in enumerate(outcome.new_messages):
            window_index = start_index + offset
            message_type = _coerce_message_type(str(message.get("type")))
            image_info: dict[str, object] | None = None
            if message_type == MessageType.IMAGE and image_cursor < len(visible_images):
                image_info = visible_images[image_cursor]
                image_cursor += 1

            fingerprint = build_event_fingerprint(
                session_id=session_id,
                current_messages=current_messages,
                window_index=window_index,
                message=message,
            )
            if self.repository.find_event_by_fingerprint(fingerprint) is not None:
                summary.skipped_events += 1
                continue

            title = str(message.get("title", "")).strip()
            if message_type == MessageType.IMAGE and media_adapter is not None and image_info is not None:
                filename = _image_filename(
                    session_name=outcome.session_name,
                    captured_at=captured_at,
                    sequence=image_cursor,
                )
                download_result = media_adapter.download_image(image_info, filename=filename)
                if not download_result.get("success"):
                    continue

                file_path = Path(str(download_result["path"])).resolve()
                if not file_path.exists():
                    continue
                file_path = _normalize_downloaded_image_path(file_path)
                media_hash = _calculate_media_hash(file_path)
                outbound_match = _match_outbound_media(
                    outbound_messages=pending_outbound,
                    consumed_outbound_ids=consumed_outbound_ids,
                    media_hash=media_hash,
                )
                if outbound_match is not None:
                    self.outbound_repository.mark_observed_in_chat(outbound_match, observed_at=captured_at)
                    summary.skipped_events += 1
                    continue

                event = self.repository.create_inbound_event(
                    event_id=_stable_event_id(fingerprint),
                    session_id=session_id,
                    captured_at=captured_at,
                    message_type=message_type,
                    text_preview=_message_text_preview(message_type, title),
                    sender_name=message.get("sender_name"),
                    fingerprint=fingerprint,
                    raw_payload=_message_payload(
                        message=message,
                        outcome=outcome,
                        window_index=window_index,
                        window_signature=window_signature,
                    ),
                )
                summary.created_events += 1

                if self.repository.find_media_by_hash(session_id=session_id, media_hash=media_hash) is not None:
                    continue
                mime_type, _ = mimetypes.guess_type(file_path.name)
                self.repository.create_media_asset(
                    media_id=_stable_media_id(event.id, media_hash),
                    event_id=event.id,
                    session_id=session_id,
                    file_path=str(file_path),
                    media_hash=media_hash,
                    mime_type=mime_type,
                )
                summary.created_media_assets += 1
                continue

            outbound_text_match = _match_outbound_text(
                outbound_messages=pending_outbound,
                consumed_outbound_ids=consumed_outbound_ids,
                session_captured_at=captured_at,
                text=title,
            )
            if outbound_text_match is not None:
                self.outbound_repository.mark_observed_in_chat(outbound_text_match, observed_at=captured_at)
                summary.skipped_events += 1
                continue

            event = self.repository.create_inbound_event(
                event_id=_stable_event_id(fingerprint),
                session_id=session_id,
                captured_at=captured_at,
                message_type=message_type,
                text_preview=_message_text_preview(message_type, title),
                sender_name=message.get("sender_name"),
                fingerprint=fingerprint,
                raw_payload=_message_payload(
                    message=message,
                    outcome=outcome,
                    window_index=window_index,
                    window_signature=window_signature,
                ),
            )
            summary.created_events += 1

        self.repository.touch_chat_session_updated_at(session_id, captured_at=captured_at)
        self.db_session.commit()
        return summary


_OUTBOUND_TEXT_RECONCILE_WINDOW = timedelta(minutes=20)


def _normalize_outbound_text(value: str | None) -> str:
    text = str(value or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return ""
    collapsed_lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(line for line in collapsed_lines if line).strip()


def _coerce_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _match_outbound_media(
    *,
    outbound_messages: list["OutboundMessage"],
    consumed_outbound_ids: set[str],
    media_hash: str,
) -> "OutboundMessage" | None:
    normalized_hash = str(media_hash or "").strip().lower()
    if not normalized_hash:
        return None
    for outbound in outbound_messages:
        if outbound.id in consumed_outbound_ids:
            continue
        outbound_hash = str(outbound.media_hash or "").strip().lower()
        if outbound_hash and outbound_hash == normalized_hash:
            consumed_outbound_ids.add(outbound.id)
            return outbound
    return None


def _match_outbound_text(
    *,
    outbound_messages: list["OutboundMessage"],
    consumed_outbound_ids: set[str],
    session_captured_at: datetime,
    text: str | None,
) -> "OutboundMessage" | None:
    normalized_text = _normalize_outbound_text(text)
    if not normalized_text:
        return None
    captured_at = _coerce_utc_datetime(session_captured_at)
    for outbound in outbound_messages:
        if outbound.id in consumed_outbound_ids:
            continue
        outbound_text = _normalize_outbound_text(outbound.normalized_text or outbound.text_preview)
        if not outbound_text or outbound_text != normalized_text:
            continue
        reference_time = _coerce_utc_datetime(outbound.sent_at or outbound.updated_at or outbound.created_at)
        if captured_at is not None and reference_time is not None:
            if abs(captured_at - reference_time) > _OUTBOUND_TEXT_RECONCILE_WINDOW:
                continue
        consumed_outbound_ids.add(outbound.id)
        return outbound
    return None
