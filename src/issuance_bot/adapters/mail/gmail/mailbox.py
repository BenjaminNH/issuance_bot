from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx


class GmailMailboxError(RuntimeError):
    """Raised when Gmail mailbox access fails in a user-actionable way."""


def _decode_base64url(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(f"{value}{padding}")


def _sanitize_filename(value: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip()
    return sanitized or "attachment.bin"


def _header_map(headers: list[dict[str, str]] | None) -> dict[str, str]:
    return {
        item.get("name", "").lower(): item.get("value", "")
        for item in headers or []
        if item.get("name")
    }


def _walk_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    parts = payload.get("parts") or []
    if not parts:
        return [payload]

    walked: list[dict[str, Any]] = []
    for part in parts:
        walked.extend(_walk_parts(part))
    return walked


def _error_payload(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _raise_google_auth_error(response: httpx.Response) -> None:
    payload = _error_payload(response)
    error_code = str(payload.get("error") or "").lower()
    description = str(payload.get("error_description") or payload.get("error") or "").strip()

    if error_code == "invalid_grant":
        raise GmailMailboxError(
            "Gmail OAuth refresh token is invalid or revoked. "
            "Please re-run Gmail OAuth bootstrap to generate a new token."
        )
    if error_code == "invalid_client":
        raise GmailMailboxError(
            "Gmail OAuth client secret is invalid. "
            "Download a fresh Desktop App client secret and re-run Gmail OAuth bootstrap."
        )

    raise GmailMailboxError(
        "Failed to refresh Gmail OAuth access token. "
        f"Google returned {response.status_code}: {description or 'unknown error'}."
    )


def _raise_gmail_api_error(response: httpx.Response) -> None:
    payload = _error_payload(response)
    error = payload.get("error")
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        status = str(error.get("status") or response.status_code)
    else:
        message = str(payload.get("error_description") or payload.get("error") or "").strip()
        status = str(response.status_code)

    if response.status_code in {401, 403}:
        raise GmailMailboxError(
            "Gmail API rejected the current credentials. "
            "Please re-run Gmail OAuth bootstrap if the token was revoked or lost required scopes."
        )

    raise GmailMailboxError(
        "Gmail API request failed. "
        f"Google returned {status}: {message or 'unknown error'}."
    )


@dataclass(slots=True)
class GmailOAuthConfig:
    client_id: str
    client_secret: str
    token_uri: str

    @classmethod
    def from_file(cls, path: Path) -> "GmailOAuthConfig":
        payload = json.loads(path.read_text(encoding="utf-8"))
        installed = payload.get("installed") or payload.get("web") or {}
        return cls(
            client_id=installed["client_id"],
            client_secret=installed["client_secret"],
            token_uri=installed.get("token_uri", "https://oauth2.googleapis.com/token"),
        )


@dataclass(slots=True)
class GmailTokenStore:
    path: Path
    payload: dict[str, Any] = field(default_factory=dict)

    def load(self) -> dict[str, Any]:
        if not self.payload:
            self.payload = json.loads(self.path.read_text(encoding="utf-8"))
        return self.payload

    def refresh_token(self) -> str:
        payload = self.load()
        refresh_token = payload.get("refresh_token")
        if not refresh_token:
            raise RuntimeError(f"Missing refresh_token in {self.path}")
        return refresh_token

    def access_token(self) -> str | None:
        return self.load().get("access_token")

    def expires_at(self) -> datetime | None:
        value = self.load().get("expiry")
        if not value:
            return None
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def update_access_token(self, *, access_token: str, expires_in: int) -> None:
        payload = self.load()
        payload["access_token"] = access_token
        payload["expiry"] = (
            datetime.now(UTC) + timedelta(seconds=max(expires_in - 60, 0))
        ).isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )


@dataclass(slots=True)
class GmailClient:
    mailbox_address: str
    oauth_config: GmailOAuthConfig
    token_store: GmailTokenStore
    http_client: httpx.Client | None = None

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=30.0)

    @classmethod
    def from_files(
        cls,
        *,
        mailbox_address: str,
        client_secret_path: Path,
        token_path: Path,
        http_client: httpx.Client | None = None,
    ) -> "GmailClient":
        return cls(
            mailbox_address=mailbox_address,
            oauth_config=GmailOAuthConfig.from_file(client_secret_path),
            token_store=GmailTokenStore(path=token_path),
            http_client=http_client,
        )

    def _bearer_token(self) -> str:
        access_token = self.token_store.access_token()
        expires_at = self.token_store.expires_at()
        if access_token and expires_at and expires_at > datetime.now(UTC):
            return access_token

        response = self.http_client.post(
            self.oauth_config.token_uri,
            data={
                "client_id": self.oauth_config.client_id,
                "client_secret": self.oauth_config.client_secret,
                "refresh_token": self.token_store.refresh_token(),
                "grant_type": "refresh_token",
            },
        )
        if not response.is_success:
            _raise_google_auth_error(response)
        payload = response.json()
        access_token = payload["access_token"]
        self.token_store.update_access_token(
            access_token=access_token,
            expires_in=int(payload.get("expires_in", 3600)),
        )
        return access_token

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self.http_client.request(
            method,
            f"https://gmail.googleapis.com/gmail/v1/users/me/{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._bearer_token()}"},
        )
        if not response.is_success:
            _raise_gmail_api_error(response)
        return response.json()

    def list_messages(self, *, query: str, max_results: int = 25) -> list[dict[str, Any]]:
        payload = self._request("GET", "messages", params={"q": query, "maxResults": max_results})
        return list(payload.get("messages") or [])

    def get_message(self, message_id: str, *, format: str = "full") -> dict[str, Any]:
        return self._request("GET", f"messages/{message_id}", params={"format": format})

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        payload = self._request("GET", f"messages/{message_id}/attachments/{attachment_id}")
        return _decode_base64url(payload["data"])


@dataclass(slots=True)
class GmailMailboxService:
    mailbox_address: str
    client_secret_path: Path
    token_path: Path
    download_root: Path
    state_path: Path
    query: str
    http_client: httpx.Client | None = None
    client: GmailClient = field(init=False)

    def __post_init__(self) -> None:
        self.client = GmailClient.from_files(
            mailbox_address=self.mailbox_address,
            client_secret_path=self.client_secret_path,
            token_path=self.token_path,
            http_client=self.http_client,
        )

    def poll_once(self, *, max_results: int = 25) -> dict[str, Any]:
        state = self._load_state()
        known_ids = set(state.get("processed_message_ids") or [])
        processed_message_ids: list[str] = []
        downloaded_attachment_count = 0

        for item in self.client.list_messages(query=self.query, max_results=max_results):
            message_id = item["id"]
            if message_id in known_ids:
                continue

            message = self.client.get_message(message_id)
            normalized = self._normalize_message(message)
            downloaded_attachment_count += len(normalized["attachments"])
            self._persist_message(normalized)
            known_ids.add(message_id)
            processed_message_ids.append(message_id)

        next_state = {
            "processed_message_ids": sorted(known_ids),
            "last_poll_at": datetime.now(UTC).isoformat(),
        }
        self._save_state(next_state)
        return {
            "processed_count": len(processed_message_ids),
            "downloaded_attachment_count": downloaded_attachment_count,
            "processed_message_ids": processed_message_ids,
            "state_path": str(self.state_path),
            "download_root": str(self.download_root),
            "query": self.query,
        }

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"processed_message_ids": []}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save_state(self, payload: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    def _normalize_message(self, message: dict[str, Any]) -> dict[str, Any]:
        payload = message.get("payload") or {}
        headers = _header_map(payload.get("headers"))
        text_chunks: list[str] = []
        html_chunks: list[str] = []
        attachments: list[dict[str, Any]] = []

        for part in _walk_parts(payload):
            body = part.get("body") or {}
            data = body.get("data")
            filename = part.get("filename") or ""
            mime_type = part.get("mimeType") or "application/octet-stream"
            attachment_id = body.get("attachmentId")

            if data and mime_type == "text/plain":
                text_chunks.append(_decode_base64url(data).decode("utf-8", errors="replace"))
                continue
            if data and mime_type == "text/html":
                html_chunks.append(_decode_base64url(data).decode("utf-8", errors="replace"))
                continue
            if not filename:
                continue

            attachment_bytes = (
                self.client.get_attachment(message["id"], attachment_id)
                if attachment_id
                else _decode_base64url(data or "")
            )
            attachments.append(
                {
                    "filename": _sanitize_filename(filename),
                    "mime_type": mime_type,
                    "size": len(attachment_bytes),
                    "content_bytes": attachment_bytes,
                }
            )

        if not text_chunks and payload.get("body", {}).get("data"):
            text_chunks.append(_decode_base64url(payload["body"]["data"]).decode("utf-8", errors="replace"))

        return {
            "id": message["id"],
            "thread_id": message.get("threadId"),
            "label_ids": list(message.get("labelIds") or []),
            "snippet": message.get("snippet"),
            "internal_date": message.get("internalDate"),
            "subject": headers.get("subject"),
            "from": headers.get("from"),
            "to": headers.get("to", self.mailbox_address),
            "body_text": "\n".join(chunk for chunk in text_chunks if chunk).strip(),
            "body_html": "\n".join(chunk for chunk in html_chunks if chunk).strip(),
            "attachments": attachments,
            "raw_headers": headers,
        }

    def _persist_message(self, message: dict[str, Any]) -> None:
        message_dir = self.download_root / message["id"]
        attachments_dir = message_dir / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        body_text = message.get("body_text") or ""
        if body_text:
            (message_dir / "body.txt").write_text(body_text, encoding="utf-8")

        metadata = {key: value for key, value in message.items() if key != "attachments"}
        metadata["attachments"] = []

        for index, attachment in enumerate(message["attachments"], start=1):
            filename = attachment["filename"]
            destination = attachments_dir / filename
            while destination.exists():
                destination = attachments_dir / f"{destination.stem}_{index}{destination.suffix}"

            destination.write_bytes(attachment["content_bytes"])
            metadata["attachments"].append(
                {
                    "filename": destination.name,
                    "mime_type": attachment["mime_type"],
                    "size": attachment["size"],
                    "path": str(destination),
                }
            )

        (message_dir / "message.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
