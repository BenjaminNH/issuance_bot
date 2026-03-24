from __future__ import annotations

import json
from pathlib import Path

from issuance_bot.adapters.mail.gmail.mailbox import GmailTokenStore, _sanitize_filename


def test_sanitize_filename_replaces_invalid_chars() -> None:
    assert _sanitize_filename('a<>:"/\\\\|?*b.pdf') == "a__________b.pdf"


def test_token_store_updates_access_token(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"refresh_token": "refresh-token"}),
        encoding="utf-8",
    )

    store = GmailTokenStore(path=token_path)
    store.update_access_token(access_token="access-token", expires_in=3600)

    payload = json.loads(token_path.read_text(encoding="utf-8"))
    assert payload["access_token"] == "access-token"
    assert payload["expiry"]
