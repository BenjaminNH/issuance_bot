from __future__ import annotations

import argparse
import json
import threading
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from issuance_bot.adapters.mail.gmail import GmailOAuthBootstrap, GmailOAuthConfig


@dataclass(slots=True)
class OAuthCallbackResult:
    code: str | None = None
    state: str | None = None
    error: str | None = None


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    server: "OAuthCallbackServer"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        self.server.result.code = query.get("code", [None])[0]
        self.server.result.state = query.get("state", [None])[0]
        self.server.result.error = query.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if self.server.result.error:
            self.wfile.write(f"OAuth failed: {self.server.result.error}".encode("utf-8"))
        else:
            self.wfile.write(b"Gmail authorization completed. You can close this browser tab now.")
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return


class OAuthCallbackServer(HTTPServer):
    def __init__(self, server_address: tuple[str, int]) -> None:
        super().__init__(server_address, OAuthCallbackHandler)
        self.result = OAuthCallbackResult()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap a Gmail OAuth token for the mail worker.")
    parser.add_argument("--client-secret", required=True, help="Path to the Google OAuth Desktop App client secret JSON.")
    parser.add_argument("--token-output", required=True, help="Path where the Gmail token JSON should be written.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback host for the temporary OAuth callback server.")
    parser.add_argument("--port", type=int, default=8765, help="Loopback port for the temporary OAuth callback server.")
    parser.add_argument("--login-hint", default=None, help="Optional Gmail address to prefill on the Google login page.")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the system browser automatically.")
    parser.add_argument("--browser-name", default="Firefox", help="Browser name used in the printed manual login instructions.")
    args = parser.parse_args()

    client_secret_path = Path(args.client_secret).resolve()
    token_path = Path(args.token_output).resolve()
    redirect_uri = f"http://{args.host}:{args.port}/callback"
    oauth_config = GmailOAuthConfig.from_file(client_secret_path)
    bootstrap = GmailOAuthBootstrap(
        oauth_config=oauth_config,
        token_path=token_path,
        redirect_uri=redirect_uri,
        login_hint=args.login_hint,
    )

    server = OAuthCallbackServer((args.host, args.port))
    auth_url = bootstrap.authorization_url()

    print(
        json.dumps(
            {
                "status": "awaiting_user_login",
                "auth_url": auth_url,
                "redirect_uri": redirect_uri,
                "token_output": str(token_path),
            },
            ensure_ascii=False,
        )
    )
    print()
    print(bootstrap.manual_login_instructions(browser_name=args.browser_name))
    if not args.no_browser:
        webbrowser.open(auth_url, new=1, autoraise=True)

    server.serve_forever()
    if server.result.error:
        raise RuntimeError(f"Google OAuth returned an error: {server.result.error}")
    if server.result.state != bootstrap.state:
        raise RuntimeError("Google OAuth state mismatch.")
    if not server.result.code:
        raise RuntimeError("Google OAuth did not return an authorization code.")

    token_payload = bootstrap.exchange_code(server.result.code)
    print(
        json.dumps(
            {
                "status": "token_written",
                "token_output": str(token_path),
                "scope": token_payload["scope"],
                "has_refresh_token": token_payload.get("refresh_token") is not None,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
