"""Thin wrapper over the Gmail REST API plus pure helpers for parsing and building email.

Only this module imports Google libraries. The adapter talks to anything with the same four-method surface
(`GmailApi`), which is what the tests fake.
"""
from __future__ import annotations

import base64
import html
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


@dataclass
class InboundEmail:
    gmail_id: str
    gmail_thread_id: str
    rfc_message_id: str | None
    sender: str                      # bare, lowercased address
    subject: str
    body: str                        # plain text, quoted history removed
    references: list[str] = field(default_factory=list)
    automated: bool = False          # auto-reply / bulk mail: never answered, to avoid mail loops


# ------------------------------------------------------------------ pure helpers

def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _walk(part: dict):
    yield part
    for child in part.get("parts") or []:
        yield from _walk(child)


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", markup)
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


_QUOTE_START = re.compile(r"^(On .+wrote:|Le .+a écrit\s*:|-{2,}\s*Original Message\s*-{2,}|_{5,}|From:\s.+)\s*$", re.I)


def strip_quoted(text: str) -> str:
    """Keep only what the sender newly wrote: drop '> ' quotes, 'On ... wrote:' (even when wrapped) and forwarded headers."""
    lines = text.replace("\r\n", "\n").split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        joined = (line + " " + lines[i + 1]).strip() if i + 1 < len(lines) else line.strip()
        if _QUOTE_START.match(line.strip()) or (line.lstrip().startswith("On ") and _QUOTE_START.match(joined)):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def parse_message(msg: dict) -> InboundEmail:
    """Turn a Gmail API `messages.get(format=full)` payload into an InboundEmail."""
    payload = msg.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    plain = rich = ""
    for part in _walk(payload):
        data = (part.get("body") or {}).get("data")
        if not data or part.get("filename"):
            continue
        if part.get("mimeType") == "text/plain" and not plain:
            plain = _decode(data)
        elif part.get("mimeType") == "text/html" and not rich:
            rich = _decode(data)
    body = strip_quoted(plain or _html_to_text(rich))
    addrs = getaddresses([headers.get("from", "")])
    auto = (headers.get("auto-submitted", "no").lower() != "no") or headers.get("precedence", "").lower() in {"bulk", "junk", "list"}
    return InboundEmail(
        gmail_id=msg["id"], gmail_thread_id=msg["threadId"], rfc_message_id=headers.get("message-id"),
        sender=(addrs[0][1] if addrs else "").strip().lower(), subject=headers.get("subject", "").strip() or "(no subject)",
        body=body, references=headers.get("references", "").split(), automated=auto)


def normalize_subject(subject: str) -> str:
    return re.sub(r"^(\s*(re|fwd?)\s*:\s*)+", "", subject, flags=re.I).strip()


def build_raw_message(*, sender: str, to: str, subject: str, body: str, in_reply_to: str | None = None,
                      references: list[str] | None = None, message_id: str | None = None) -> tuple[str, str]:
    """Plain-text MIME message as Gmail's base64url `raw`. Returns (raw, rfc_message_id)."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to, subject
    msg["Message-ID"] = message_id or make_msgid(domain="travel-agent.local")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = " ".join(dict.fromkeys([*(references or []), in_reply_to]))
    msg["Auto-Submitted"] = "auto-generated"   # lets other autoresponders (and this agent) avoid mail loops
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode(), msg["Message-ID"]


# ------------------------------------------------------------------ real API

class GmailApi:
    """Everything the adapter needs from Gmail. One instance must be used from one thread only."""

    def __init__(self, service):
        self._svc = service
        self._users = service.users()

    @classmethod
    def from_token(cls, token_path: str | Path) -> "GmailApi":
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        path = Path(token_path).expanduser()
        creds = Credentials.from_authorized_user_file(str(path), SCOPES)
        if not creds.valid:
            if not (creds.expired and creds.refresh_token):
                raise RuntimeError("Gmail token is invalid and cannot be refreshed; rerun scripts/gmail_auth.py.")
            creds.refresh(Request())
            path.write_text(creds.to_json())
        return cls(build("gmail", "v1", credentials=creds, cache_discovery=False))

    def profile_email(self) -> str:
        return self._users.getProfile(userId="me").execute()["emailAddress"].lower()

    def list_unread(self, query: str) -> list[str]:
        resp = self._users.messages().list(userId="me", q=query, maxResults=25).execute()
        return [m["id"] for m in resp.get("messages", [])][::-1]   # oldest first

    def get_message(self, message_id: str) -> dict:
        return self._users.messages().get(userId="me", id=message_id, format="full").execute()

    def mark_read(self, message_id: str) -> None:
        self._users.messages().modify(userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}).execute()

    def send(self, raw: str, gmail_thread_id: str | None = None) -> dict:
        body = {"raw": raw} | ({"threadId": gmail_thread_id} if gmail_thread_id else {})
        sent = self._users.messages().send(userId="me", body=body).execute()
        return {"id": sent["id"], "threadId": sent["threadId"]}

    def find_sent(self, rfc_message_id: str) -> dict | None:
        """Look for a message we already sent (used to avoid duplicate sends after a crash)."""
        resp = self._users.messages().list(userId="me", q=f"in:sent rfc822msgid:{rfc_message_id.strip('<>')}", maxResults=1).execute()
        found = resp.get("messages", [])
        return {"id": found[0]["id"], "threadId": found[0]["threadId"]} if found else None
