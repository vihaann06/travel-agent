"""Sprint 6A: Gmail adapter with a fake Gmail API and the scripted (mocked) LLM. No network, no real mailbox."""
import base64
import email as emaillib
from email import policy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.services import gmail_adapter, llm
from backend.services.disruptions import DisruptionEvent, handle_flight_disruption
from backend.database import get_db
from backend.services.gmail_adapter import GmailAdapter, GmailConfig, GmailRuntime, ensure_identities
from backend.services.gmail_client import InboundEmail, build_raw_message, normalize_subject, parse_message, strip_quoted
from test_workflow import env, interp, q, send  # noqa: F401

ME, MGR, AGENT = "me@personal.test", "boss@personal.test", "agent@gmail.test"


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGmail:
    """Just enough of the Gmail API: a mailbox, a sent folder, and switches to inject failures."""

    def __init__(self):
        self.messages, self.unread, self.sent = {}, [], []
        self.fail_sends = 0
        self.fail_mark_read = False
        self.on_list = None
        self.read_ids = []

    def add(self, gid, thread, sender=ME, subject="Chicago trip", body="hello", msgid=None, references="", **headers):
        hdrs = {"From": f"Someone <{sender}>", "To": AGENT, "Subject": subject, "Message-ID": msgid or f"<{gid}@mail.test>", **headers}
        if references:
            hdrs["References"] = references
        self.messages[gid] = {"id": gid, "threadId": thread, "payload": {
            "headers": [{"name": k, "value": v} for k, v in hdrs.items()], "mimeType": "text/plain", "body": {"data": b64(body)}}}
        self.unread.append(gid)
        return gid

    # --- GmailApi surface
    def profile_email(self):
        return AGENT

    def list_unread(self, query):
        if self.on_list:
            self.on_list()
        return list(self.unread)

    def get_message(self, gid):
        return self.messages[gid]

    def mark_read(self, gid):
        if self.fail_mark_read:
            raise RuntimeError("label update failed")
        self.read_ids.append(gid)
        self.unread = [u for u in self.unread if u != gid]

    def send(self, raw, gmail_thread_id=None):
        if self.fail_sends:
            self.fail_sends -= 1
            raise RuntimeError("gmail unavailable")
        msg = emaillib.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
        out = {"id": f"S{len(self.sent) + 1}", "threadId": gmail_thread_id or f"NEW{len(self.sent) + 1}", "msg": msg,
               "body": msg.get_content().strip()}
        self.sent.append(out)
        return {"id": out["id"], "threadId": out["threadId"]}

    def find_sent(self, rfc_id):
        return next(({"id": s["id"], "threadId": s["threadId"]} for s in self.sent if s["msg"]["Message-ID"] == rfc_id), None)


def make_cfg(employees=None, manager=None):
    return GmailConfig(enabled=True, agent_email=AGENT, credentials_path=Path("c.json"), token_path=Path("t.json"), poll_interval=1.0,
                       employees={ME: "Me"} if employees is None else employees, manager={MGR: "Boss"} if manager is None else manager)


def bind(employee_id=3):
    """Give a seeded traveler (and their manager) the allowlisted 'real' addresses, as ensure_identities does for new users."""
    with get_db() as conn:
        conn.execute("UPDATE employees SET email = ? WHERE id = (SELECT manager_id FROM employees WHERE id = ?)", (MGR, employee_id))
        conn.execute("UPDATE employees SET email = ? WHERE id = ?", (ME, employee_id))


@pytest.fixture()
def gm(env, monkeypatch):
    bind(3)
    fake = FakeGmail()
    return fake, GmailAdapter(fake, make_cfg()), env


@pytest.fixture()
def no_backoff(monkeypatch):
    monkeypatch.setattr(gmail_adapter, "_due", lambda *a, **k: True)


def count(table, where="1=1", *p):
    return q(f"SELECT COUNT(*) n FROM {table} WHERE {where}", *p)[0]["n"]


# ---------------------------------------------------------------- the round trip

def test_new_gmail_thread_creates_trip_and_replies_in_the_same_gmail_thread(gm):
    fake, adapter, llmfake = gm
    trips_before = count("trips")
    llmfake.queue += [interp("new_trip", {"destination": "ORD"})]
    fake.add("m1", "T1", subject="Chicago trip", body="I need to go to Chicago", msgid="<a@x>")
    stats = adapter.poll_once()
    assert (stats["received"], stats["sent"]) == (1, 1)

    reply = fake.sent[0]
    assert reply["msg"]["To"] == ME and reply["msg"]["From"] == AGENT
    assert reply["threadId"] == "T1" and reply["msg"]["Subject"] == "Re: Chicago trip"
    assert reply["msg"]["In-Reply-To"] == "<a@x>" and "<a@x>" in reply["msg"]["References"]
    assert reply["body"].startswith("[ask_missing_information]")

    assert count("trips") == trips_before + 1
    th = q("SELECT * FROM threads ORDER BY id DESC LIMIT 1")[0]
    assert (th["employee_id"], th["subject"]) == (3, "Chicago trip")
    assert q("SELECT gmail_thread_id FROM gmail_threads WHERE thread_id = ?", th["id"])[0]["gmail_thread_id"] == "T1"
    assert fake.read_ids == ["m1"]
    assert q("SELECT status FROM gmail_inbound")[0]["status"] == "done"
    assert q("SELECT status, gmail_thread_id FROM gmail_deliveries")[0] == {"status": "sent", "gmail_thread_id": "T1"}


def test_reply_in_gmail_updates_the_same_trip_and_keeps_headers_threaded(gm):
    fake, adapter, llmfake = gm
    llmfake.queue += [interp("new_trip", {"destination": "ORD"}), interp("provide_information", {"origin": "BOS", "departure_date": "2026-12-15"})]
    fake.add("m1", "T1", subject="Chicago trip", body="I need to go to Chicago", msgid="<a@x>")
    adapter.poll_once()
    trips = count("trips")
    first_id = fake.sent[0]["msg"]["Message-ID"]

    quoted = "From Boston on Dec 15\n\nOn Mon, Dec 7, 2026 at 3:00 PM Agent <agent@gmail.test> wrote:\n> Which city are you leaving from?\n> Thanks"
    fake.add("m2", "T1", subject="Re: Chicago trip", body=quoted, msgid="<b@x>", references=f"<a@x> {first_id}")
    adapter.poll_once()

    assert count("trips") == trips  # same trip, not a new one
    assert llmfake.interpret_calls[-1]["email"]["body"] == "From Boston on Dec 15"  # quoted history stripped
    trip = q("SELECT origin, destination, departure_date FROM trips ORDER BY id DESC LIMIT 1")[0]
    assert (trip["origin"], trip["destination"], trip["departure_date"]) == ("BOS", "ORD", "2026-12-15")
    second = fake.sent[1]
    assert second["body"].startswith("[propose_options]") and second["threadId"] == "T1"
    assert second["msg"]["Subject"] == "Re: Chicago trip"  # never "Re: Re:"
    assert second["msg"]["In-Reply-To"] == "<b@x>"
    assert first_id in second["msg"]["References"] and "<a@x>" in second["msg"]["References"]


# ---------------------------------------------------------------- who is allowed in

def test_other_senders_own_mail_and_autoreplies_are_ignored(gm):
    fake, adapter, llmfake = gm
    fake.add("s1", "T9", sender="stranger@evil.test", body="Book me everything")
    fake.add("s2", "T9", sender=AGENT, body="my own message")
    fake.add("s3", "T9", sender=ME, body="Out of office", **{"Auto-Submitted": "auto-replied"})
    fake.add("s4", "T9", sender=ME, body="newsletter", Precedence="bulk")
    threads = count("threads")
    stats = adapter.poll_once()
    assert stats == {"received": 0, "retried": 0, "sent": 0}
    assert llmfake.interpret_calls == [] and fake.sent == [] and count("threads") == threads
    assert {r["status"] for r in q("SELECT status FROM gmail_inbound")} == {"ignored"}
    assert fake.read_ids == []  # unrelated mail is left exactly as it was


# ---------------------------------------------------------------- idempotency

def test_polling_the_same_message_twice_never_repeats_a_booking(gm):
    fake, adapter, llmfake = gm
    fake.fail_mark_read = True  # the message stays unread, so every poll sees it again
    llmfake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"}, authorizes=True)]
    fake.add("m1", "T1", subject="Book it", body="Book the cheapest BOS-ORD flight on Dec 15")
    seats = q("SELECT available_seats s FROM flights WHERE id = 13")[0]["s"]
    for _ in range(3):
        adapter.poll_once()
    assert len(llmfake.interpret_calls) == 1
    assert count("bookings", "flight_id = 13") == 1 and q("SELECT available_seats s FROM flights WHERE id = 13")[0]["s"] == seats - 1
    assert count("messages", "direction = 'inbound' AND external_id = 'gmail:m1'") == 1
    assert len(fake.sent) == 1
    fake.fail_mark_read = False
    adapter.poll_once()
    assert fake.read_ids == ["m1"] and len(fake.sent) == 1


def test_failed_send_is_retried_without_rebooking_and_never_resent_once_delivered(gm, no_backoff):
    fake, adapter, llmfake = gm
    fake.fail_sends = 1
    llmfake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"}, authorizes=True)]
    fake.add("m1", "T1", subject="Book it", body="Book it")
    adapter.poll_once()
    assert fake.sent == [] and q("SELECT status, attempts FROM gmail_deliveries")[0] == {"status": "failed", "attempts": 1}
    assert count("bookings", "flight_id = 13") == 1
    adapter.poll_once()
    assert len(fake.sent) == 1 and "[booking_confirmed]" in fake.sent[0]["body"]
    adapter.poll_once()
    adapter.poll_once()
    assert len(fake.sent) == 1 and count("bookings", "flight_id = 13") == 1 and len(llmfake.interpret_calls) == 1


def test_crash_between_send_and_bookkeeping_does_not_send_twice(gm):
    fake, adapter, llmfake = gm
    llmfake.queue += [interp("new_trip", {"destination": "ORD"})]
    fake.add("m1", "T1", subject="Chicago", body="Chicago please")
    adapter.poll_once()
    assert len(fake.sent) == 1
    # simulate a crash that lost the bookkeeping after Gmail accepted the message
    from backend.database import get_db
    with get_db() as conn:
        conn.execute("UPDATE gmail_deliveries SET status = 'sending', gmail_message_id = NULL")
    adapter.poll_once()
    assert len(fake.sent) == 1 and q("SELECT status FROM gmail_deliveries")[0]["status"] == "sent"


def test_interpretation_failure_retries_and_resumes_without_a_duplicate_trip_or_inbound(gm, monkeypatch, no_backoff):
    fake, adapter, llmfake = gm
    llmfake.queue += [interp("new_trip", {"destination": "ORD"})]
    real, calls = llmfake.interpret_email, {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise llm.LLMError("temporary outage")
        return real(**kw)

    monkeypatch.setattr(llm, "interpret_email", flaky)
    trips = count("trips")
    fake.add("m1", "T1", subject="Chicago trip", body="I need to go to Chicago")
    adapter.poll_once()
    assert fake.sent == [] and fake.read_ids == [] and q("SELECT status, attempts FROM gmail_inbound")[0] == {"status": "failed", "attempts": 1}
    assert count("trips") == trips + 1 and count("gmail_threads") == 1  # conversation already attached to its trip
    adapter.poll_once()
    assert len(fake.sent) == 1 and fake.read_ids == ["m1"]
    assert count("trips") == trips + 1 and count("messages", "external_id = 'gmail:m1'") == 1
    assert q("SELECT status FROM gmail_inbound")[0]["status"] == "done"


def test_reply_composition_failure_is_retried_and_the_booking_is_not_repeated(gm, monkeypatch, no_backoff):
    fake, adapter, llmfake = gm
    llmfake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"}, authorizes=True)]
    real, calls = llmfake.compose_email, {"n": 0}

    def flaky(ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise llm.LLMError("compose outage")
        return real(ctx)

    monkeypatch.setattr(llm, "compose_email", flaky)
    fake.add("m1", "T1", subject="Book it", body="Book it")
    adapter.poll_once()
    assert fake.sent == [] and count("bookings", "flight_id = 13") == 1
    assert q("SELECT status FROM communications WHERE kind = 'employee_reply' ORDER BY id DESC LIMIT 1")[0]["status"] == "failed"
    adapter.poll_once()
    assert len(fake.sent) == 1 and "[booking_confirmed]" in fake.sent[0]["body"]
    assert count("bookings", "flight_id = 13") == 1 and len(llmfake.interpret_calls) == 1


# ---------------------------------------------------------------- what must never be emailed

def test_approval_request_goes_to_the_real_manager_and_the_reply_books_the_trip(env):
    bind(4)
    fake = FakeGmail()
    adapter = GmailAdapter(fake, make_cfg())
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    fake.add("m1", "T1", subject="Urgent", body="Book me BOS-ORD Thursday, go ahead")
    adapter.poll_once()
    approval = q("SELECT id, status FROM approvals ORDER BY id DESC LIMIT 1")[0]
    assert approval["status"] == "pending" and count("bookings", "trip_id = 7") == 0
    to = {s["msg"]["To"]: s for s in fake.sent}
    assert set(to) == {MGR, ME}  # approval request to the real manager, "pending" notice to the employee; nobody else
    assert f"APPROVE {approval['id']}" in to[MGR]["body"] and to[MGR]["msg"]["Subject"]
    assert all("acme-corp.example" not in str(s["msg"]["To"]) for s in fake.sent)

    # a stranger cannot approve; the manager can, and only through the deterministic approval workflow
    fake.add("x1", "TX", sender="stranger@evil.test", body=f"APPROVE {approval['id']}")
    fake.add("a1", "TM", sender=MGR, subject="Re: approval", body=f"APPROVE {approval['id']}\n\nOn Mon, Agent wrote:\n> approve?")
    adapter.poll_once()
    assert q("SELECT status FROM approvals WHERE id = ?", approval["id"])[0]["status"] == "approved"
    assert count("bookings", "trip_id = 7 AND status = 'confirmed'") == 1
    assert "[booking_confirmed]" in fake.sent[-1]["body"] and fake.sent[-1]["msg"]["To"] == ME and fake.sent[-1]["threadId"] == "T1"
    sent_before = len(fake.sent)
    adapter.poll_once()  # replaying the manager mail never books or sends again
    assert len(fake.sent) == sent_before and count("bookings", "trip_id = 7") == 1


def test_approvals_for_seeded_managers_stay_simulated(gm):
    fake, adapter, llmfake = gm
    adapter.poll_once()
    llmfake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    send("Book me BOS-ORD Thursday", employee_id=6, subject="Simulated user")  # Tom: acme address, seeded manager 2
    assert q("SELECT recipient FROM outbox ORDER BY id DESC LIMIT 1")[0]["recipient"].endswith("@acme-corp.example")
    assert adapter.poll_once()["sent"] == 0 and fake.sent == [] and count("gmail_outbox_deliveries") == 0


def test_seeded_history_is_never_sent_and_simulated_threads_stay_simulated(gm):
    fake, adapter, llmfake = gm
    assert adapter.poll_once() == {"received": 0, "retried": 0, "sent": 0}  # first poll sets the baseline; seeded messages are older
    llmfake.queue += [interp("provide_information", {"destination": "ORD"})]
    send("a simulated-UI reply", thread_id=1)  # Priya's seeded, non-Gmail thread
    assert adapter.poll_once()["sent"] == 0 and fake.sent == []
    assert q("SELECT status FROM gmail_deliveries")[0]["status"] == "skipped"


def test_seeded_addresses_are_rejected_as_gmail_identities(env):
    cfg = make_cfg(employees={"priya.nair@acme-corp.example": "Priya"})
    assert any("acme-corp.example" in p for p in cfg.problems())
    fake = FakeGmail()
    adapter = GmailAdapter(fake, cfg)
    adapter.poll_once()
    env.queue += [interp("provide_information", {"destination": "ORD"})]
    from backend.services import workflow
    workflow.handle_incoming_email(body="x", thread_id=1, external_id="gmail:zz")
    adapter._link_thread(InboundEmail("zz", "TZ", "<z@x>", "priya.nair@acme-corp.example", "s", "x"), 1)  # linked thread: only the address guard can stop it
    assert adapter._deliver_outbound() == 0 and fake.sent == [] and count("gmail_deliveries") == 0


# ---------------------------------------------------------------- proactive disruption through Gmail

def test_disruption_email_reaches_the_real_inbox_and_the_reply_completes_the_replacement(env):
    fake = FakeGmail()
    bind(5)  # Elena, booked on VS 4 (#20), becomes the allowlisted traveler
    adapter = GmailAdapter(fake, make_cfg())
    adapter.poll_once()  # baseline
    handle_flight_disruption(DisruptionEvent(event_id="evt-1", flight_id=20, type="cancellation"))
    assert adapter.poll_once()["sent"] == 1
    note = fake.sent[0]
    assert note["msg"]["To"] == ME and note["body"].startswith("[disruption_replacement_options]")
    assert q("SELECT thread_id FROM gmail_threads")[0]["thread_id"] == 3  # the existing London thread is now linked

    env.queue += [interp("select_flight", selected=22, authorizes=True)]
    fake.add("r1", note["threadId"], subject=note["msg"]["Subject"], body="Please book the first alternative.", msgid="<r1@x>")
    adapter.poll_once()
    assert [(b["flight_id"], b["status"]) for b in q("SELECT flight_id, status FROM bookings WHERE trip_id = 3 ORDER BY id")] == [(20, "replaced"), (22, "confirmed")]
    assert "[replacement_confirmed]" in fake.sent[1]["body"] and fake.sent[1]["msg"]["In-Reply-To"] == "<r1@x>"


# ---------------------------------------------------------------- pure helpers

def test_quoted_text_is_stripped():
    assert strip_quoted("Option 2 please\n\nOn Tue, Dec 8, 2026 at 9:00 AM Travel Agent <a@b.c>\nwrote:\n> old stuff") == "Option 2 please"
    assert strip_quoted("Yes\n> quoted\nthanks") == "Yes\nthanks"
    assert strip_quoted("Go ahead\n\n-----Original Message-----\nFrom: x\nold") == "Go ahead"
    assert strip_quoted("Only new text") == "Only new text"


def test_parse_message_prefers_plain_text_and_falls_back_to_html():
    multi = {"id": "1", "threadId": "t", "payload": {"headers": [{"name": "From", "value": "A B <A.B@Example.com>"}, {"name": "Subject", "value": "Hi"}],
             "mimeType": "multipart/alternative", "parts": [{"mimeType": "text/plain", "body": {"data": b64("plain wins")}},
                                                           {"mimeType": "text/html", "body": {"data": b64("<p>html loses</p>")}}]}}
    e = parse_message(multi)
    assert (e.sender, e.body, e.subject, e.automated) == ("a.b@example.com", "plain wins", "Hi", False)
    html_only = {"id": "2", "threadId": "t", "payload": {"headers": [], "mimeType": "text/html", "body": {"data": b64("<div>Book it<br>please</div>")}}}
    assert parse_message(html_only).body == "Book it\nplease" and parse_message(html_only).subject == "(no subject)"


def test_outgoing_message_headers_and_subject_normalisation():
    raw, mid = build_raw_message(sender=AGENT, to=ME, subject="Re: X", body="hi", in_reply_to="<b>", references=["<a>"], message_id="<ta-1@t>")
    msg = emaillib.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
    assert (mid, msg["In-Reply-To"], msg["References"], msg["Message-ID"]) == ("<ta-1@t>", "<b>", "<a> <b>", "<ta-1@t>")
    assert normalize_subject("Re: RE: Fwd: Chicago trip") == "Chicago trip"


# ---------------------------------------------------------------- runtime, status, UI contract

def test_gmail_is_disabled_by_default_and_the_simulated_inbox_still_works(env):
    from backend.main import app
    with TestClient(app) as client:
        st = client.get("/api/gmail/status").json()
        assert st["enabled"] is False and st["state"] == "disabled" and st["agent_email"]
        threads = client.get("/api/threads").json()
        assert threads and {t["source"] for t in threads} == {"simulated"}
        env.queue += [interp("provide_information", {"destination": "ORD"})]
        assert client.post("/api/threads/1/emails", json={"body": "ping"}).status_code == 200


def test_gmail_thread_is_marked_as_gmail_in_the_thread_list(gm):
    from backend.main import app
    fake, adapter, llmfake = gm
    llmfake.queue += [interp("new_trip", {"destination": "ORD"})]
    fake.add("m1", "T1", subject="Chicago trip", body="Chicago please")
    adapter.poll_once()
    with TestClient(app) as client:
        by_subject = {t["subject"]: t["source"] for t in client.get("/api/threads").json()}
    assert by_subject["Chicago trip"] == "gmail" and by_subject["London conference travel"] == "simulated"


def test_runtime_reports_misconfiguration_and_never_starts_a_thread(env):
    for cfg, needle in [(make_cfg(employees={}), "GMAIL_EMPLOYEES"), (make_cfg(manager={}), "GMAIL_MANAGER"),
                        (make_cfg(employees={"priya.nair@acme-corp.example": "P"}), "acme-corp.example"),
                        (make_cfg(employees={MGR: "Same"}), "must not also be an employee")]:
        rt = GmailRuntime(cfg)
        rt.start()
        assert rt.state == "misconfigured" and rt._thread is None and any(needle in p for p in rt.status()["problems"]), needle
    cfg = make_cfg()
    cfg.enabled = False
    rt = GmailRuntime(cfg)
    rt.start()
    assert rt.state == "disabled" and rt._thread is None


def test_identities_are_created_once_with_a_shared_manager_and_seeded_users_survive(env):
    cfg = make_cfg(employees={ME: "Ann", "bob@personal.test": "Bob"})
    before = count("employees")
    ids = ensure_identities(cfg)
    assert ensure_identities(cfg) == ids and count("employees") == before + 3  # two employees + one manager, no duplicates on rerun
    rows = {r["email"]: r for r in q("SELECT * FROM employees")}
    mgr = rows[MGR]["id"]
    assert rows[ME]["manager_id"] == rows["bob@personal.test"]["manager_id"] == mgr and rows[MGR]["manager_id"] is None
    assert ids[ME] != ids["bob@personal.test"] and rows["priya.nair@acme-corp.example"]["manager_id"] == 1  # simulated users untouched
    # separate trips/threads per employee: each gets their own conversation
    env.queue += [interp("new_trip", {"destination": "ORD"}), interp("new_trip", {"destination": "SFO"})]
    a = send("Chicago", employee_id=ids[ME], subject="A")
    b = send("SF", employee_id=ids["bob@personal.test"], subject="B")
    assert a.trip_id != b.trip_id and a.thread_id != b.thread_id


def test_two_real_employees_share_a_manager_and_stay_separate_through_gmail(env):
    cfg = make_cfg(employees={ME: "Ann", "bob@personal.test": "Bob"})
    ensure_identities(cfg)
    fake = FakeGmail()
    adapter = GmailAdapter(fake, cfg)
    env.queue += [interp("new_trip", {"destination": "ORD"}), interp("new_trip", {"destination": "SFO"})]
    fake.add("a", "TA", sender=ME, subject="Ann trip", body="Chicago")
    fake.add("b", "TB", sender="bob@personal.test", subject="Bob trip", body="San Francisco")
    adapter.poll_once()
    assert {s["msg"]["To"]: s["threadId"] for s in fake.sent} == {ME: "TA", "bob@personal.test": "TB"}
    rows = q("SELECT th.subject, e.email, th.trip_id FROM threads th JOIN employees e ON e.id = th.employee_id WHERE th.subject IN ('Ann trip','Bob trip')")
    assert {r["subject"]: r["email"] for r in rows} == {"Ann trip": ME, "Bob trip": "bob@personal.test"} and len({r["trip_id"] for r in rows}) == 2
    # Bob cannot continue Ann's Gmail thread
    fake.add("c", "TA", sender="bob@personal.test", subject="Re: Ann trip", body="hijack")
    sent = len(fake.sent)
    adapter.poll_once()
    assert len(fake.sent) == sent and q("SELECT status FROM gmail_inbound WHERE gmail_message_id = 'c'")[0]["status"] == "ignored"


def test_runtime_without_token_is_not_authenticated(env, tmp_path):
    cfg = make_cfg()
    cfg.token_path = tmp_path / "missing.json"
    rt = GmailRuntime(cfg)
    rt.start()
    assert rt.state == "not_authenticated" and "gmail_auth.py" in rt.last_error and rt._thread is None


def test_runtime_rejects_a_token_for_the_wrong_mailbox(env):
    fake = FakeGmail()
    fake.profile_email = lambda: "someone.else@gmail.com"
    rt = GmailRuntime(make_cfg(), api_factory=lambda: fake)
    rt._run()
    assert rt.state == "error" and "someone.else@gmail.com" in rt.last_error


def test_runtime_polls_and_reports_connected(env):
    fake = FakeGmail()
    rt = GmailRuntime(make_cfg(), api_factory=lambda: fake)
    fake.on_list = rt._stop.set  # stop after the first cycle
    rt._run()
    assert rt.state == "connected" and rt.last_poll_at and rt.last_error is None
    st = rt.status()
    assert st["employees"] == ["m***@personal.test"] and st["manager_email"] == "b***@personal.test"  # masked
