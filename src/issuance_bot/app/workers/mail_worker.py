from __future__ import annotations

import time
from typing import Callable

import httpx

from issuance_bot.adapters.mail.gmail import GmailMailboxService
from issuance_bot.infra.settings import AppSettings, load_settings


def gmail_requirements(settings: AppSettings) -> list[str]:
    missing: list[str] = []
    if not settings.gmail_mailbox_address:
        missing.append("gmail_mailbox_address")
    if settings.gmail_client_secret_path is None:
        missing.append("gmail_client_secret_path")
    elif not settings.gmail_client_secret_path.exists():
        missing.append("gmail_client_secret_path_exists")
    if settings.gmail_token_path is None:
        missing.append("gmail_token_path")
    elif not settings.gmail_token_path.exists():
        missing.append("gmail_token_path_exists")
    return missing


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    requires = gmail_requirements(app_settings)
    configured = not requires
    status = "configured" if configured else "not_configured"
    details = (
        "Gmail mailbox configuration is present for OAuth-based polling."
        if configured
        else "Gmail mailbox address, OAuth client secret, and token path are required."
    )
    return {
        "worker": "mail_worker",
        "status": status,
        "capabilities": {
            "name": "mail.gmail",
            "configured": configured,
            "status": status,
            "details": details,
            "gmail_mailbox_address": app_settings.gmail_mailbox_address,
            "gmail_client_secret_path": (
                str(app_settings.gmail_client_secret_path)
                if app_settings.gmail_client_secret_path is not None
                else None
            ),
            "gmail_token_path": (
                str(app_settings.gmail_token_path)
                if app_settings.gmail_token_path is not None
                else None
            ),
            "gmail_poll_seconds": app_settings.gmail_poll_seconds,
            "gmail_search_query": app_settings.gmail_search_query,
            "gmail_sync_state_path": str(app_settings.resolved_gmail_sync_state_path),
            "mail_download_root": str(app_settings.resolved_mail_dir),
            "requires": requires,
        },
    }


def gmail_service(
    *,
    settings: AppSettings,
    http_client: httpx.Client | None = None,
) -> GmailMailboxService:
    assert settings.gmail_mailbox_address is not None
    assert settings.gmail_client_secret_path is not None
    assert settings.gmail_token_path is not None
    return GmailMailboxService(
        mailbox_address=settings.gmail_mailbox_address,
        client_secret_path=settings.gmail_client_secret_path,
        token_path=settings.gmail_token_path,
        download_root=settings.resolved_mail_dir,
        state_path=settings.resolved_gmail_sync_state_path,
        query=settings.gmail_search_query,
        http_client=http_client,
    )


def run(
    *,
    settings: AppSettings | None = None,
    once: bool = False,
    http_client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    summary = worker_summary(settings=settings)
    if summary["status"] != "configured":
        raise RuntimeError(f"{summary['worker']} cannot start: {summary['capabilities']['details']}")

    app_settings = settings or load_settings()
    service = gmail_service(settings=app_settings, http_client=http_client)

    if once:
        result = service.poll_once()
        return {"worker": "mail_worker", **result}

    while True:
        service.poll_once()
        sleep_fn(app_settings.gmail_poll_seconds)
