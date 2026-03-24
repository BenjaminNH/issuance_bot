from __future__ import annotations

import json
from pathlib import Path

from issuance_bot.adapters.mail.gmail import GmailOAuthBootstrap, GmailOAuthConfig, code_challenge_for


def test_code_challenge_is_deterministic() -> None:
    verifier = "test-verifier-value"
    assert code_challenge_for(verifier) == code_challenge_for(verifier)


def test_oauth_config_loads_installed_shape(tmp_path: Path) -> None:
    secret_path = tmp_path / "client_secret.json"
    secret_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "client-id",
                    "client_secret": "client-secret",
                }
            }
        ),
        encoding="utf-8",
    )

    config = GmailOAuthConfig.from_file(secret_path)
    assert config.client_id == "client-id"
    assert config.client_secret == "client-secret"


def test_authorization_url_contains_pkce_and_login_hint(tmp_path: Path) -> None:
    bootstrap = GmailOAuthBootstrap(
        oauth_config=GmailOAuthConfig(client_id="client-id", client_secret="client-secret"),
        token_path=tmp_path / "token.json",
        redirect_uri="http://127.0.0.1:8765/callback",
        login_hint="bot@example.com",
    )

    auth_url = bootstrap.authorization_url()
    assert "code_challenge=" in auth_url
    assert "login_hint=bot%40example.com" in auth_url
