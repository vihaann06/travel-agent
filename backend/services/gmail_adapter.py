"""Gmail adapter: a thin shell around handle_incoming_email().

Inbound : poll the agent mailbox for unread mail from the one allowlisted sender -> handle_incoming_email().
Outbound: every employee-facing `messages` row the workflow writes for the mapped employee is sent through Gmail.
No business logic lives here. Safety rules enforced in this file:
  * only the allowlist (GMAIL_EMPLOYEES + GMAIL_MANAGER) is answered; the agent's own mail, other senders and auto-replies are ignored;
  * mail goes only to allowlisted addresses, never an @acme-corp.example one; employee mail is routed to the workflow, manager replies
    (APPROVE/REJECT <id>) to the deterministic approval workflow, and approval requests go to the real manager;
  * outbox rows for seeded managers stay simulated;
  * only messages created after the first poll (the "baseline") are sent, so seeded history is never emailed;
  * `gmail_inbound` / `gmail_deliveries` make polling idempotent: a processed message is never reprocessed
    and a delivered message is never resent.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from email.utils import getaddresses
from datetime import datetime, timezone
from pathlib import Path

from ..database import execute, fetch_all, fetch_one, get_db, record_event
from . import llm
from .gmail_client import GmailApi, InboundEmail, build_raw_message, normalize_subject, parse_message
from .workflow import handle_incoming_email, handle_manager_email, retry_communication

log = logging.getLogger("gmail")

BLOCKED_DOMAIN = "acme-corp.example"
MAX_ATTEMPTS = 5
PROACTIVE_PREFIXES = ("disruption_", "flight_delay_")


# ------------------------------------------------------------------ configuration

def _people(raw: str) -> dict[str, str]:
    """'Name <a@x>, b@y' -> {address: display name}. Addresses are lowercased; a missing name falls back to the local part."""
    return {addr.strip().lower(): (name.strip() or addr.split("@")[0].title()) for name, addr in getaddresses([raw]) if "@" in addr}


@dataclass
class GmailConfig:
    enabled: bool
    agent_email: str
    credentials_path: Path
    token_path: Path
    poll_interval: float
    employees: dict[str, str] = field(default_factory=dict)   # real address -> display name; the only senders answered as travelers
    manager: dict[str, str] = field(default_factory=dict)     # at most one {address: name}; the only manager who can approve

    @classmethod
    def from_env(cls) -> "GmailConfig":
        env = os.environ.get
        try:
            interval = max(1.0, float(env("GMAIL_POLL_INTERVAL", "5")))
        except ValueError:
            interval = 5.0
        return cls(enabled=env("GMAIL_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"},
                   agent_email=env("GMAIL_AGENT_EMAIL", "").strip().lower(),
                   credentials_path=Path(env("GMAIL_CREDENTIALS_PATH", "~/.config/travel-agent/credentials.json")).expanduser(),
                   token_path=Path(env("GMAIL_TOKEN_PATH", "~/.config/travel-agent/token.json")).expanduser(),
                   poll_interval=interval, employees=_people(env("GMAIL_EMPLOYEES", "")), manager=_people(env("GMAIL_MANAGER", "")))

    @property
    def manager_email(self) -> str:
        return next(iter(self.manager), "")

    @property
    def allowlist(self) -> set[str]:
        return {*self.employees, *self.manager}

    def problems(self) -> list[str]:
        out = []
        if not self.agent_email:
            out.append("GMAIL_AGENT_EMAIL is not set.")
        if not self.employees:
            out.append("GMAIL_EMPLOYEES is not set (e.g. 'Ann <ann@example.com>, Bob <bob@example.com>').")
        if len(self.manager) != 1:
            out.append("GMAIL_MANAGER must contain exactly one address.")
        for addr in self.allowlist:
            if addr.endswith("@" + BLOCKED_DOMAIN):
                out.append(f"{addr}: real addresses only, never @{BLOCKED_DOMAIN}.")
            if addr == self.agent_email:
                out.append(f"{addr}: must differ from the agent's own address.")
        if set(self.employees) & set(self.manager):
            out.append("The manager must not also be an employee.")
        return out


def ensure_identities(cfg: GmailConfig) -> dict[str, int]:
    """Idempotently create the real manager and employee rows (employees all report to the manager). Returns {address: employee id}.
    Existing rows, including every seeded simulated user, are left alone."""
    ids: dict[str, int] = {}
    with get_db(immediate=True) as conn:
        for addr, name in cfg.manager.items():
            row = fetch_one(conn, "SELECT id FROM employees WHERE email = ?", (addr,))
            mgr = row["id"] if row else execute(conn, "INSERT INTO employees (name, email, manager_id) VALUES (?, ?, NULL)", (name, addr))
        for addr, name in cfg.employees.items():
            row = fetch_one(conn, "SELECT id FROM employees WHERE email = ?", (addr,))
            if row:
                conn.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mgr, row["id"]))
            ids[addr] = row["id"] if row else execute(conn, "INSERT INTO employees (name, email, manager_id) VALUES (?, ?, ?)", (name, addr, mgr))
    return ids


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now_utc().replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _due(updated_at: str, attempts: int, base: float) -> bool:
    """Exponential backoff on wall-clock time, capped at 60 s."""
    elapsed = (_now_utc() - datetime.fromisoformat(updated_at.replace("Z", "+00:00"))).total_seconds()
    return elapsed >= min(60.0, base * 2 ** max(attempts - 1, 0))


# ------------------------------------------------------------------ adapter

class GmailAdapter:
    def __init__(self, api, cfg: GmailConfig):
        self.api, self.cfg = api, cfg

    def poll_once(self) -> dict:
        """One polling cycle. Safe to call repeatedly; every step is idempotent."""
        self._ensure_baseline()
        stats = {"received": self._poll_inbound(), "retried": self._retry_failed_communications()}
        stats["sent"] = self._deliver_outbound() + self._deliver_manager_requests()
        return stats

    # ---------------------------------------------------------- inbound

    def _ensure_baseline(self) -> None:
        with get_db(immediate=True) as conn:
            if not fetch_one(conn, "SELECT 1 FROM gmail_state WHERE key = 'baseline_message_id'"):
                top = fetch_one(conn, "SELECT COALESCE(MAX(id), 0) AS m FROM messages")["m"]
                conn.execute("INSERT INTO gmail_state (key, value) VALUES ('baseline_message_id', ?)", (str(top),))
                top = fetch_one(conn, "SELECT COALESCE(MAX(id), 0) AS m FROM outbox")["m"]
                conn.execute("INSERT INTO gmail_state (key, value) VALUES ('baseline_outbox_id', ?)", (str(top),))

    def _baseline(self, conn) -> int:
        return int(fetch_one(conn, "SELECT value FROM gmail_state WHERE key = 'baseline_message_id'")["value"])

    def _poll_inbound(self) -> int:
        handled = 0
        for gid in self.api.list_unread("in:inbox is:unread (" + " OR ".join(f"from:{a}" for a in sorted(self.cfg.allowlist)) + ")"):
            handled += bool(self._process_inbound(gid))
        return handled

    def _record_inbound(self, gid: str, status: str, error: str | None = None, thread_id: int | None = None, bump: int = 0) -> None:
        with get_db(immediate=True) as conn:
            conn.execute("INSERT INTO gmail_inbound (gmail_message_id, status, attempts, error, thread_id, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                         "ON CONFLICT(gmail_message_id) DO UPDATE SET status = excluded.status, attempts = attempts + ?, "
                         "error = excluded.error, thread_id = COALESCE(excluded.thread_id, thread_id), updated_at = excluded.updated_at",
                         (gid, status, bump, error, thread_id, _stamp(), bump))

    def _mark_read(self, gid: str) -> None:
        try:
            self.api.mark_read(gid)
        except Exception as e:  # harmless: 'done' rows are never reprocessed, the next poll retries the label change
            log.warning("could not mark %s read: %s", gid, e)

    def _process_inbound(self, gid: str) -> bool:
        with get_db() as conn:
            row = fetch_one(conn, "SELECT * FROM gmail_inbound WHERE gmail_message_id = ?", (gid,))
        if row and row["status"] == "done":
            self._mark_read(gid)
            return False
        if row and (row["status"] in ("gave_up", "ignored") or (row["status"] == "failed" and not _due(row["updated_at"], row["attempts"], self.cfg.poll_interval))):
            return False

        email = parse_message(self.api.get_message(gid))
        if email.sender == self.cfg.agent_email or email.sender not in self.cfg.allowlist or email.automated:
            self._record_inbound(gid, "ignored", f"ignored: sender={email.sender!r} automated={email.automated}")
            return False
        if not email.body:
            self._record_inbound(gid, "done", "empty body")
            self._mark_read(gid)
            return False
        if email.sender == self.cfg.manager_email:
            return self._process_manager(gid, email)

        with get_db() as conn:
            emp = fetch_one(conn, "SELECT id FROM employees WHERE email = ?", (email.sender,))
            link = fetch_one(conn, "SELECT g.*, th.employee_id FROM gmail_threads g JOIN threads th ON th.id = g.thread_id WHERE g.gmail_thread_id = ?",
                             (email.gmail_thread_id,))
        if not emp:
            self._record_inbound(gid, "failed", "sender has no employee row yet (identities are created at startup)")
            return False
        if link and link["employee_id"] != emp["id"]:
            self._record_inbound(gid, "ignored", "Gmail thread belongs to a different employee than its sender")
            return False

        external_id = f"gmail:{gid}"
        self._record_inbound(gid, "processing", bump=1)
        try:
            if link:
                result = handle_incoming_email(body=email.body, thread_id=link["thread_id"], external_id=external_id)
            else:
                result = handle_incoming_email(body=email.body, employee_id=emp["id"],
                                               subject=normalize_subject(email.subject), external_id=external_id)
        except Exception as e:
            self._on_inbound_error(gid, email, external_id, e)
            return False
        self._link_thread(email, result.thread_id)
        self._record_inbound(gid, "done", thread_id=result.thread_id)
        self._mark_read(gid)
        return not result.duplicate

    def _process_manager(self, gid: str, email: InboundEmail) -> bool:
        """Manager replies go to the deterministic approval workflow (APPROVE/REJECT <id>); no LLM decides anything financial."""
        self._record_inbound(gid, "processing", bump=1)
        try:
            result = handle_manager_email(sender=email.sender, body=email.body)
        except Exception as e:
            config_problem = isinstance(e, llm.LLMConfigError)
            with get_db() as conn:
                attempts = fetch_one(conn, "SELECT attempts FROM gmail_inbound WHERE gmail_message_id = ?", (gid,))["attempts"]
            self._record_inbound(gid, "gave_up" if attempts >= MAX_ATTEMPTS and not config_problem else "failed",
                                 f"{type(e).__name__}: {e}", bump=-1 if config_problem else 0)
            log.warning("manager mail %s failed: %s", gid, e)
            return False
        self._record_inbound(gid, "done", result.message if result.action == "manager_command_refused" else None)
        self._mark_read(gid)
        return True

    def _on_inbound_error(self, gid: str, email: InboundEmail, external_id: str, err: Exception) -> None:
        with get_db() as conn:
            msg = fetch_one(conn, "SELECT id, thread_id FROM messages WHERE external_id = ?", (external_id,))
            decided = msg and fetch_one(conn, "SELECT 1 FROM events WHERE event_type = 'agent.decision' "
                                              "AND json_extract(payload_json, '$.inbound_message_id') = ?", (msg["id"],))
        if msg:  # keep the Gmail conversation attached to the same trip even though the workflow failed part-way
            self._link_thread(email, msg["thread_id"])
        if decided:  # state was committed; only reply composition failed, which _retry_failed_communications handles
            self._record_inbound(gid, "done", f"reply pending: {err}", thread_id=msg["thread_id"])
            self._mark_read(gid)
            return
        config_problem = isinstance(err, llm.LLMConfigError)
        with get_db() as conn:
            attempts = fetch_one(conn, "SELECT attempts FROM gmail_inbound WHERE gmail_message_id = ?", (gid,))["attempts"]
        status = "gave_up" if attempts >= MAX_ATTEMPTS and not config_problem else "failed"
        self._record_inbound(gid, status, f"{type(err).__name__}: {err}", bump=-1 if config_problem else 0)
        log.warning("inbound %s %s: %s", gid, status, err)

    def _link_thread(self, email: InboundEmail, thread_id: int) -> None:
        """Persist Gmail thread id <-> internal thread id, and remember the newest Message-ID for In-Reply-To."""
        refs = json.dumps([*email.references, *([email.rfc_message_id] if email.rfc_message_id else [])])
        with get_db(immediate=True) as conn:
            conn.execute("INSERT OR IGNORE INTO gmail_threads (gmail_thread_id, thread_id, subject, created_at) VALUES (?, ?, ?, ?)",
                         (email.gmail_thread_id, thread_id, normalize_subject(email.subject), _stamp()))
            conn.execute("UPDATE gmail_threads SET last_rfc_message_id = COALESCE(?, last_rfc_message_id), references_json = ? "
                         "WHERE gmail_thread_id = ? AND thread_id = ?", (email.rfc_message_id, refs, email.gmail_thread_id, thread_id))

    # ---------------------------------------------------------- failed composition retries

    def _retry_failed_communications(self) -> int:
        """Re-compose emails whose LLM call failed, for Gmail threads only. Never touches bookings or approvals."""
        with get_db() as conn:
            failed = fetch_all(conn, "SELECT c.id FROM communications c JOIN gmail_threads g ON g.thread_id = c.thread_id "
                                     "WHERE c.status = 'failed' GROUP BY c.id")
        retried = 0
        for c in failed:
            key = f"comm_retry:{c['id']}"
            with get_db() as conn:
                state = fetch_one(conn, "SELECT value FROM gmail_state WHERE key = ?", (key,))
            attempts, at = (json.loads(state["value"]) if state else (0, _stamp()))
            first_sighting = state is None
            if first_sighting or attempts >= 3 or not _due(at, attempts, 10):
                if first_sighting:  # start the clock; the LLM call that just failed gets a pause before the first retry
                    with get_db(immediate=True) as conn:
                        conn.execute("INSERT OR IGNORE INTO gmail_state (key, value) VALUES (?, ?)", (key, json.dumps([0, at])))
                continue
            with get_db(immediate=True) as conn:
                conn.execute("INSERT INTO gmail_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             (key, json.dumps([attempts + 1, _stamp()])))
            try:
                retry_communication(c["id"])
                retried += 1
            except Exception as e:
                log.warning("communication %s retry failed: %s", c["id"], e)
        return retried

    # ---------------------------------------------------------- outbound

    def _deliver_outbound(self) -> int:
        """Employee-facing emails: every message the workflow wrote to an allowlisted real employee address."""
        marks = ",".join("?" * len(self.cfg.employees))
        with get_db() as conn:
            rows = fetch_all(conn, f"""
                SELECT m.id, m.thread_id, m.body, m.subject, lower(m.recipient) AS recipient FROM messages m
                WHERE m.direction = 'outbound' AND m.id > ? AND lower(m.recipient) IN ({marks})
                  AND NOT EXISTS (SELECT 1 FROM gmail_deliveries d WHERE d.message_id = m.id AND d.status IN ('sent', 'skipped'))
                ORDER BY m.id""", (self._baseline(conn), *self.cfg.employees))
        return sum(bool(self._send_one(m)) for m in rows)

    def _deliver_manager_requests(self) -> int:
        """Approval requests queued in the outbox for the real manager. Other outbox rows (seeded managers) stay simulated."""
        mgr = self.cfg.manager_email
        if not mgr or mgr.endswith("@" + BLOCKED_DOMAIN) or mgr == self.cfg.agent_email:
            return 0
        with get_db() as conn:
            base = int(fetch_one(conn, "SELECT value FROM gmail_state WHERE key = 'baseline_outbox_id'")["value"])
            rows = fetch_all(conn, """SELECT o.* FROM outbox o WHERE o.id > ? AND lower(o.recipient) = ?
                                      AND NOT EXISTS (SELECT 1 FROM gmail_outbox_deliveries d WHERE d.outbox_id = o.id AND d.status = 'sent')
                                      ORDER BY o.id""", (base, mgr))
        sent = 0
        for o in rows:
            rfc_id = f"<ta-ob-{o['id']}@travel-agent.local>"
            with get_db(immediate=True) as conn:
                d = fetch_one(conn, "SELECT * FROM gmail_outbox_deliveries WHERE outbox_id = ?", (o["id"],))
                if d and d["status"] == "failed" and (d["attempts"] >= MAX_ATTEMPTS or not _due(d["sent_at"] or d["created_at"], d["attempts"], self.cfg.poll_interval)):
                    continue
                crashed = bool(d) and d["status"] == "sending"
                conn.execute("INSERT INTO gmail_outbox_deliveries (outbox_id, status, attempts, created_at) VALUES (?, 'sending', 1, ?) "
                             "ON CONFLICT(outbox_id) DO UPDATE SET status = 'sending', attempts = attempts + 1, sent_at = ?", (o["id"], _stamp(), _stamp()))
            try:
                found = self.api.find_sent(rfc_id) if crashed else None
                if not found:
                    raw, _ = build_raw_message(sender=self.cfg.agent_email, to=mgr, subject=o["subject"], body=o["body"], message_id=rfc_id)
                    found = self.api.send(raw)
            except Exception as e:
                with get_db(immediate=True) as conn:
                    conn.execute("UPDATE gmail_outbox_deliveries SET status = 'failed', error = ?, sent_at = ? WHERE outbox_id = ?", (f"{type(e).__name__}: {e}", _stamp(), o["id"]))
                log.warning("manager email %s failed: %s", o["id"], e)
                continue
            with get_db(immediate=True) as conn:
                conn.execute("UPDATE gmail_outbox_deliveries SET status = 'sent', error = NULL, gmail_message_id = ?, sent_at = ? WHERE outbox_id = ?", (found["id"], _stamp(), o["id"]))
                record_event(conn, "gmail.sent", {"outbox_id": o["id"], "trip_id": o["trip_id"], "approval_id": o["approval_id"], "to": "manager",
                                                  "gmail_message_id": found["id"]}, _stamp())
            sent += 1
        return sent

    def _is_proactive(self, conn, message_id: int) -> bool:
        comm = fetch_one(conn, "SELECT context_json FROM communications WHERE message_id = ?", (message_id,))
        return bool(comm) and json.loads(comm["context_json"]).get("action", "").startswith(PROACTIVE_PREFIXES)

    def _send_one(self, m: dict) -> bool:
        to = m["recipient"]
        if to not in self.cfg.employees or to.endswith("@" + BLOCKED_DOMAIN) or to == self.cfg.agent_email:
            return False  # allowlist guard: never email a seeded/fake address, a stranger, or ourselves
        mid = m["id"]
        rfc_id = f"<ta-{mid}@travel-agent.local>"  # deterministic, so a crash between send and bookkeeping can be detected
        with get_db(immediate=True) as conn:
            d = fetch_one(conn, "SELECT * FROM gmail_deliveries WHERE message_id = ?", (mid,))
            if d and d["status"] == "failed" and (d["attempts"] >= MAX_ATTEMPTS or not _due(d["sent_at"] or d["created_at"], d["attempts"], self.cfg.poll_interval)):
                return False
            link = fetch_one(conn, "SELECT * FROM gmail_threads WHERE thread_id = ?", (m["thread_id"],))
            if not link and not self._is_proactive(conn, mid):
                conn.execute("INSERT OR REPLACE INTO gmail_deliveries (message_id, status, attempts, error, created_at) VALUES (?, 'skipped', 0, 'simulated thread', ?)", (mid, _stamp()))
                return False
            crashed_mid_send = bool(d) and d["status"] == "sending"
            conn.execute("INSERT INTO gmail_deliveries (message_id, status, attempts, created_at) VALUES (?, 'sending', 1, ?) "
                         "ON CONFLICT(message_id) DO UPDATE SET status = 'sending', attempts = attempts + 1, sent_at = ?",
                         (mid, _stamp(), _stamp()))
        try:
            sent = self.api.find_sent(rfc_id) if crashed_mid_send else None
            if not sent:
                subject = ("Re: " + link["subject"]) if link else (m["subject"] or "Update on your trip")
                raw, _ = build_raw_message(sender=self.cfg.agent_email, to=to, subject=subject, body=m["body"], message_id=rfc_id,
                                           in_reply_to=link["last_rfc_message_id"] if link else None,
                                           references=json.loads(link["references_json"]) if link else None)
                sent = self.api.send(raw, link["gmail_thread_id"] if link else None)
        except Exception as e:
            with get_db(immediate=True) as conn:
                conn.execute("UPDATE gmail_deliveries SET status = 'failed', error = ?, sent_at = ? WHERE message_id = ?", (f"{type(e).__name__}: {e}", _stamp(), mid))
            log.warning("send of message %s failed: %s", mid, e)
            return False
        with get_db(immediate=True) as conn:
            conn.execute("UPDATE gmail_deliveries SET status = 'sent', error = NULL, gmail_thread_id = ?, gmail_message_id = ?, sent_at = ? WHERE message_id = ?",
                         (sent["threadId"], sent["id"], _stamp(), mid))
            if link:
                refs = json.loads(link["references_json"])
                if link["last_rfc_message_id"]:
                    refs.append(link["last_rfc_message_id"])
                conn.execute("UPDATE gmail_threads SET last_rfc_message_id = ?, references_json = ? WHERE gmail_thread_id = ?",
                             (rfc_id, json.dumps(list(dict.fromkeys(refs))), link["gmail_thread_id"]))
            else:  # proactive email opened a brand-new Gmail conversation for this internal thread
                conn.execute("INSERT OR IGNORE INTO gmail_threads (gmail_thread_id, thread_id, subject, last_rfc_message_id, created_at) VALUES (?, ?, ?, ?, ?)",
                             (sent["threadId"], m["thread_id"], normalize_subject(m["subject"] or ""), rfc_id, _stamp()))
            record_event(conn, "gmail.sent", {"message_id": mid, "thread_id": m["thread_id"], "gmail_message_id": sent["id"],
                                              "gmail_thread_id": sent["threadId"]}, _stamp())
        return True


# ------------------------------------------------------------------ background runtime + status

class GmailRuntime:
    """Owns the polling thread. Disabled, mis-configured or unauthenticated Gmail never starts a thread."""

    def __init__(self, cfg: GmailConfig | None = None, api_factory=None):
        self.cfg = cfg or GmailConfig.from_env()
        self._custom_factory = api_factory is not None   # tests inject a fake API and need no token file
        self._factory = api_factory or (lambda: GmailApi.from_token(self.cfg.token_path))
        self.state, self.problems = "disabled", []
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.cfg.enabled:
            return
        self.problems = self.cfg.problems()
        if not self.problems:
            ensure_identities(self.cfg)   # real employee/manager rows; idempotent
        if self.problems:
            self.state = "misconfigured"
        elif not self._custom_factory and not self.cfg.token_path.exists():
            self.state, self.last_error = "not_authenticated", "No token found. Run: .venv/bin/python scripts/gmail_auth.py"
        else:
            self.state = "connecting"
            self._thread = threading.Thread(target=self._run, name="gmail-poller", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self) -> None:
        adapter = None
        while not self._stop.is_set():
            try:
                if adapter is None:
                    api = self._factory()
                    actual = api.profile_email()
                    if actual != self.cfg.agent_email:
                        self.state = "error"
                        self.last_error = f"Authenticated as {actual}, but GMAIL_AGENT_EMAIL is {self.cfg.agent_email}. Rerun scripts/gmail_auth.py."
                        return
                    adapter = GmailAdapter(api, self.cfg)
                adapter.poll_once()
                self.state, self.last_error, self.last_poll_at = "connected", None, _stamp()
            except Exception as e:  # network blips, expired tokens, etc.: report and keep trying
                self.state, self.last_error = "error", f"{type(e).__name__}: {e}"
                log.warning("gmail poll failed: %s", e)
            self._stop.wait(self.cfg.poll_interval)

    def status(self) -> dict:
        counts = {"linked_threads": 0, "inbound_failed": 0, "deliveries_failed": 0, "deliveries_sent": 0}
        try:
            with get_db() as conn:
                counts = {"linked_threads": fetch_one(conn, "SELECT COUNT(*) AS n FROM gmail_threads")["n"],
                          "inbound_failed": fetch_one(conn, "SELECT COUNT(*) AS n FROM gmail_inbound WHERE status IN ('failed','gave_up')")["n"],
                          "deliveries_failed": fetch_one(conn, "SELECT COUNT(*) AS n FROM gmail_deliveries WHERE status = 'failed'")["n"],
                          "deliveries_sent": fetch_one(conn, "SELECT COUNT(*) AS n FROM gmail_deliveries WHERE status = 'sent'")["n"]}
        except Exception:
            pass
        mask = lambda e: e[:1] + "***" + e[e.find("@"):]
        return {"enabled": self.cfg.enabled, "state": self.state, "agent_email": self.cfg.agent_email,
                "employees": [mask(e) for e in self.cfg.employees], "manager_email": mask(self.cfg.manager_email) if self.cfg.manager_email else None,
                "poll_interval_seconds": self.cfg.poll_interval, "last_poll_at": self.last_poll_at, "last_error": self.last_error,
                "problems": self.problems, **counts}


_runtime: GmailRuntime | None = None


def start_runtime() -> GmailRuntime:
    global _runtime
    _runtime = GmailRuntime()
    _runtime.start()
    return _runtime


def stop_runtime() -> None:
    if _runtime:
        _runtime.stop()


def get_runtime() -> GmailRuntime:
    return _runtime or GmailRuntime()
