from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx


GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _urlsafe_b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def generate_code_verifier(length: int = 64) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def code_challenge_for(verifier: str) -> str:
    return _urlsafe_b64(hashlib.sha256(verifier.encode("ascii")).digest())


@dataclass(slots=True)
class GmailOAuthConfig:
    client_id: str
    client_secret: str
    token_uri: str = DEFAULT_TOKEN_URI
    auth_uri: str = DEFAULT_AUTH_URI

    @classmethod
    def from_file(cls, path: Path) -> "GmailOAuthConfig":
        payload = json.loads(path.read_text(encoding="utf-8"))
        installed = payload.get("installed") or payload.get("web") or {}
        return cls(
            client_id=installed["client_id"],
            client_secret=installed["client_secret"],
            token_uri=installed.get("token_uri", DEFAULT_TOKEN_URI),
            auth_uri=installed.get("auth_uri", DEFAULT_AUTH_URI),
        )


@dataclass(slots=True)
class GmailOAuthBootstrap:
    oauth_config: GmailOAuthConfig
    token_path: Path
    redirect_uri: str
    login_hint: str | None = None
    scope: str = GMAIL_READONLY_SCOPE
    state: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    code_verifier: str = field(default_factory=generate_code_verifier)
    http_client: httpx.Client | None = None

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=30.0)

    def authorization_url(self) -> str:
        params = {
            "client_id": self.oauth_config.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": self.state,
            "code_challenge": code_challenge_for(self.code_verifier),
            "code_challenge_method": "S256",
        }
        if self.login_hint:
            params["login_hint"] = self.login_hint
        return f"{self.oauth_config.auth_uri}?{urlencode(params)}"

    def manual_login_instructions(self, *, browser_name: str = "Firefox") -> str:
        auth_url = self.authorization_url()
        login_hint = self.login_hint or "<your-gmail@example.com>"
        return (
            f"Open this URL in {browser_name} and complete Google login for {login_hint}:\n"
            f"{auth_url}\n\n"
            f"After consent, Google will redirect to {self.redirect_uri}. "
            "Leave this local callback server running until the browser finishes."
        )

    def exchange_code(self, code: str) -> dict[str, Any]:
        response = self.http_client.post(
            self.oauth_config.token_uri,
            data={
                "client_id": self.oauth_config.client_id,
                "client_secret": self.oauth_config.client_secret,
                "code": code,
                "code_verifier": self.code_verifier,
                "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri,
            },
        )
        response.raise_for_status()
        payload = response.json()
        expiry = datetime.now(UTC) + timedelta(seconds=int(payload.get("expires_in", 3600)))
        token_payload = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token"),
            "scope": payload.get("scope", self.scope),
            "token_type": payload.get("token_type", "Bearer"),
            "expiry": expiry.isoformat(),
            "client_id": self.oauth_config.client_id,
            "token_uri": self.oauth_config.token_uri,
        }
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(
            json.dumps(token_payload, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        return token_payload
