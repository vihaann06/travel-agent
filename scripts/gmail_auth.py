"""One-time Gmail OAuth for the agent mailbox.

    .venv/bin/python scripts/gmail_auth.py

Opens a browser, asks you to sign in as GMAIL_AGENT_EMAIL, and saves the token to GMAIL_TOKEN_PATH (chmod 600).
The token is only written if the authenticated mailbox matches GMAIL_AGENT_EMAIL. Never commit credentials or tokens.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import backend  # noqa: E402,F401  (loads .env)

from google_auth_oauthlib.flow import InstalledAppFlow  # noqa: E402
from googleapiclient.discovery import build  # noqa: E402

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


def main() -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()  # so --help never starts the flow
    agent = os.environ.get("GMAIL_AGENT_EMAIL", "").strip().lower()
    creds_path = Path(os.environ.get("GMAIL_CREDENTIALS_PATH", "~/.config/travel-agent/credentials.json")).expanduser()
    token_path = Path(os.environ.get("GMAIL_TOKEN_PATH", "~/.config/travel-agent/token.json")).expanduser()
    if not agent:
        print("GMAIL_AGENT_EMAIL is not set in .env"); return 1
    if not creds_path.exists():
        print(f"OAuth client file not found: {creds_path}"); return 1

    print(f"A browser window will open. Sign in as {agent} and allow access.")
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
    creds = flow.run_local_server(port=0, login_hint=agent, prompt="consent")

    actual = build("gmail", "v1", credentials=creds, cache_discovery=False).users().getProfile(userId="me").execute()["emailAddress"].lower()
    if actual != agent:
        print(f"Authenticated as {actual}, but GMAIL_AGENT_EMAIL is {agent}. Token NOT saved. Rerun and choose the right account.")
        return 1

    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json())
    token_path.chmod(0o600)
    print(f"OK: authenticated as {actual}. Token saved to {token_path}")
    print("Next: set GMAIL_EMPLOYEES, GMAIL_MANAGER and GMAIL_ENABLED=true in .env, then restart the backend.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
