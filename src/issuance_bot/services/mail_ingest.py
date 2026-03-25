from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from issuance_bot.domain.enums import ProcessingStatus
from issuance_bot.infra.db.repositories import MailRepository


class MailCaseMatcherProtocol(Protocol):
    def match_case_id(self, *, message_metadata: dict[str, Any]) -> str | None: ...


@dataclass(slots=True)
class MailIngestSummary:
    status: str
    message_id: str
    attachment_count: int
    case_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class MailPollIngestSummary:
    status: str
    scanned_messages: int
    processed_messages: int
    skipped_messages: int
    missing_messages: int
    created_attachments: int

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class MailIngestService:
    db_session: Any
    repository: MailRepository = field(init=False)
    case_matcher: MailCaseMatcherProtocol | None = None

    def __post_init__(self) -> None:
        self.repository = MailRepository(self.db_session)

    def ingest_processed_messages(
        self,
        *,
        processed_message_ids: list[str],
        download_root: Path,
    ) -> list[MailIngestSummary]:
        summaries: list[MailIngestSummary] = []
        root = download_root.resolve()
        for message_id in processed_message_ids:
            summaries.append(self.ingest_message(message_id=message_id, download_root=root))
        return summaries

    def ingest_poll_result(
        self,
        *,
        poll_result: dict[str, Any],
        download_root: Path,
    ) -> MailPollIngestSummary:
        message_ids = [
            str(item).strip()
            for item in (poll_result.get("processed_message_ids") or [])
            if str(item).strip()
        ]
        if not message_ids:
            root = download_root.resolve()
            if not root.exists():
                return MailPollIngestSummary(
                    status="ingested",
                    scanned_messages=0,
                    processed_messages=0,
                    skipped_messages=0,
                    missing_messages=0,
                    created_attachments=0,
                )
            message_ids = [
                child.name
                for child in sorted(root.iterdir())
                if child.is_dir() and (child / "message.json").exists()
            ]

        summaries = self.ingest_processed_messages(
            processed_message_ids=message_ids,
            download_root=download_root,
        )
        return MailPollIngestSummary(
            status="ingested",
            scanned_messages=len(message_ids),
            processed_messages=sum(1 for item in summaries if item.status == "processed"),
            skipped_messages=sum(1 for item in summaries if item.status == "skipped"),
            missing_messages=sum(1 for item in summaries if item.status == "missing"),
            created_attachments=sum(item.attachment_count for item in summaries if item.status == "processed"),
        )

    def ingest_message(self, *, message_id: str, download_root: Path) -> MailIngestSummary:
        existing = self.repository.get_message(message_id)
        if existing is not None:
            return MailIngestSummary(
                status="skipped",
                message_id=message_id,
                attachment_count=existing.attachment_count,
                case_id=existing.case_id,
            )

        message_dir = download_root / message_id
        metadata_path = message_dir / "message.json"
        if not metadata_path.exists():
            return MailIngestSummary(status="missing", message_id=message_id, attachment_count=0)

        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        case_id = self.case_matcher.match_case_id(message_metadata=metadata) if self.case_matcher else None
        attachment_rows = list(metadata.get("attachments") or [])
        body_path = message_dir / "body.txt"
        received_at = _parse_internal_date(metadata.get("internal_date"))

        self.repository.create_message(
            message_id=message_id,
            thread_id=_as_optional_string(metadata.get("thread_id")),
            subject=_as_optional_string(metadata.get("subject")),
            sender_address=_as_optional_string(metadata.get("from")),
            recipient_address=_as_optional_string(metadata.get("to")),
            snippet=_as_optional_string(metadata.get("snippet")),
            message_dir=str(message_dir.resolve()),
            raw_message_path=str(metadata_path.resolve()),
            body_text_path=str(body_path.resolve()) if body_path.exists() else None,
            received_at=received_at,
            attachment_count=len(attachment_rows),
            processed_status=ProcessingStatus.COMPLETED,
            case_id=case_id,
        )

        for attachment in attachment_rows:
            filename = _as_optional_string(attachment.get("filename")) or "attachment.bin"
            path_value = _as_optional_string(attachment.get("path"))
            if path_value is None:
                continue
            self.repository.create_attachment(
                attachment_id=_stable_attachment_id(message_id=message_id, file_path=path_value),
                message_id=message_id,
                case_id=case_id,
                filename=filename,
                file_path=str(Path(path_value).resolve()),
                mime_type=_as_optional_string(attachment.get("mime_type")),
                size_bytes=int(attachment.get("size") or 0),
            )

        self.db_session.commit()
        return MailIngestSummary(
            status="processed",
            message_id=message_id,
            attachment_count=len(attachment_rows),
            case_id=case_id,
        )


def _parse_internal_date(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        timestamp_ms = int(text)
    except ValueError:
        return None
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC)


def _stable_attachment_id(*, message_id: str, file_path: str) -> str:
    encoded = f"{message_id}|{Path(file_path).name}|{file_path}".encode("utf-8")
    return f"mailatt_{hashlib.sha1(encoded).hexdigest()[:24]}"


def _as_optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
