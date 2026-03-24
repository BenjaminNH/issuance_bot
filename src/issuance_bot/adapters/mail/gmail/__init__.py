"""Gmail adapter package."""

from issuance_bot.adapters.mail.gmail.mailbox import (
    GmailClient,
    GmailMailboxError,
    GmailMailboxService,
    GmailOAuthConfig as GmailMailboxOAuthConfig,
    GmailTokenStore,
)
from issuance_bot.adapters.mail.gmail.oauth import (
    DEFAULT_AUTH_URI,
    DEFAULT_TOKEN_URI,
    GMAIL_READONLY_SCOPE,
    GmailOAuthBootstrap,
    GmailOAuthConfig,
    code_challenge_for,
    generate_code_verifier,
)

__all__ = [
    "DEFAULT_AUTH_URI",
    "DEFAULT_TOKEN_URI",
    "GMAIL_READONLY_SCOPE",
    "GmailClient",
    "GmailMailboxError",
    "GmailMailboxOAuthConfig",
    "GmailMailboxService",
    "GmailOAuthBootstrap",
    "GmailOAuthConfig",
    "GmailTokenStore",
    "code_challenge_for",
    "generate_code_verifier",
]
