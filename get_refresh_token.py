#!/usr/bin/env python3
"""One-time OAuth login helper for the Google Analytics (GA4) MCP server.

Run this once, log into the Google account that has access to your GA4
property, and it prints (and saves) the refresh token the server needs.

    python get_refresh_token.py

It reads GOOGLE_ANALYTICS_CLIENT_ID / GOOGLE_ANALYTICS_CLIENT_SECRET from .env
(or prompts for them), opens your browser to Google's consent screen, then
writes GOOGLE_ANALYTICS_REFRESH_TOKEN back into .env.

Requires an OAuth client of type "Desktop app" (Google Cloud Console ->
APIs & Services -> Credentials).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Read-only Analytics scope (reporting + admin reads).
SCOPES = [
    "https://www.googleapis.com/auth/analytics.readonly",  # run reports + read config
    "https://www.googleapis.com/auth/analytics.edit",  # create/update config (write tools)
    "https://www.googleapis.com/auth/analytics.manage.users.readonly",  # read access bindings
]

ENV_PATH = Path(__file__).resolve().parent / ".env"


def _load_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(ENV_PATH)
    except ImportError:
        pass


def _prompt(label: str, current: str | None) -> str:
    if current:
        return current
    value = input(f"Enter {label}: ").strip()
    if not value:
        print(f"Error: {label} is required.", file=sys.stderr)
        sys.exit(1)
    return value


def _upsert_env_var(key: str, value: str) -> None:
    """Write or replace KEY=value in .env, creating the file if needed."""
    lines: list[str] = []
    found = False
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith(f"{key}="):
                lines[i] = f"{key}={value}"
                found = True
                break
    if not found:
        lines.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    _load_env()

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print(
            "Error: google-auth-oauthlib is not installed.\n"
            "Run: pip install -r requirements.txt",
            file=sys.stderr,
        )
        sys.exit(1)

    client_id = _prompt("OAuth client ID", os.environ.get("GOOGLE_ANALYTICS_CLIENT_ID"))
    client_secret = _prompt(
        "OAuth client secret", os.environ.get("GOOGLE_ANALYTICS_CLIENT_SECRET")
    )

    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }

    flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)

    print("\nOpening your browser to log in to Google...")
    print("Pick the Google account that has access to your GA4 property.\n")

    try:
        credentials = flow.run_local_server(
            port=0, prompt="consent", access_type="offline"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"\nLogin failed: {exc}", file=sys.stderr)
        print(
            "If this machine has no browser, run get_refresh_token.py on a "
            "computer that does, then copy the refresh token into .env.",
            file=sys.stderr,
        )
        sys.exit(1)

    refresh_token = credentials.refresh_token
    if not refresh_token:
        print(
            "\nNo refresh token returned. Revoke prior access at "
            "https://myaccount.google.com/permissions and try again.",
            file=sys.stderr,
        )
        sys.exit(1)

    print("\n" + "=" * 60)
    print("SUCCESS - your refresh token:")
    print(refresh_token)
    print("=" * 60)

    _upsert_env_var("GOOGLE_ANALYTICS_CLIENT_ID", client_id)
    _upsert_env_var("GOOGLE_ANALYTICS_CLIENT_SECRET", client_secret)
    _upsert_env_var("GOOGLE_ANALYTICS_REFRESH_TOKEN", refresh_token)
    print(f"\nSaved to {ENV_PATH}")
    print(
        "Optionally set GOOGLE_ANALYTICS_DEFAULT_PROPERTY_ID in .env so you "
        "don't have to pass property_id on every call."
    )


if __name__ == "__main__":
    main()
