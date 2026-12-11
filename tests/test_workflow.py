"""Sprint 3: end-to-end email workflow with a scripted (mocked) LLM. Real LLM calls are covered by scripts/live_check.py."""
import pytest
from fastapi.testclient import TestClient

from backend.database import connect
from backend.services import llm, workflow
from backend.services.llm import ComposedEmail, ConstraintUpdates, EmailInterpretation, HardRequirements, LLMConfigError, SoftPreferences


class FakeLLM:
    """Queue of interpretations; compose echoes the action/context so tests can assert on what the backend told the LLM."""

    def __init__(self):
        self.queue, self.contexts, self.interpret_calls = [], [], []

    def interpret_email(self, **kw):
        self.interpret_calls.append(kw)
        return self.queue.pop(0)

    def compose_email(self, context):
        self.contexts.append(context)
        body = f"[{context['action']}] to {context['recipient']['name']}"
        return ComposedEmail(subject=f"Re: {context['thread_subject']}", body=body)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "wf.db"))
    from backend.seed import seed
    seed()
    fake = FakeLLM()
    monkeypatch.setattr(llm, "interpret_email", fake.interpret_email)
    monkeypatch.setattr(llm, "compose_email", fake.compose_email)
    monkeypatch.setattr(llm, "ensure_configured", lambda: None)
    return fake


def interp(intent="provide_information", updates=None, hard=None, soft=None, removed=(), authorizes=False, selected=None,
           authorizes_cancellation=False, date_certainty="specific", accepts_disrupted_flight=False):
    return EmailInterpretation(intent=intent, constraint_updates=ConstraintUpdates(**(updates or {})),
                               hard_requirements=HardRequirements(**(hard or {})), soft_preferences=SoftPreferences(**(soft or {})),
                               removed_constraints=list(removed), authorizes_booking=authorizes, selected_flight_id=selected, summary="t",
                               authorizes_cancellation=authorizes_cancellation, date_certainty=date_certainty,
                               accepts_disrupted_flight=accepts_disrupted_flight)


def q(sql, *p):
    c = connect()
    try:
        return [dict(r) for r in c.execute(sql, p).fetchall()]
    finally:
        c.close()


def send(body="x", **kw):
    return workflow.handle_incoming_email(body=body, **kw)


def last_ctx(env):
    return env.contexts[-1]


# 1 + 2: incomplete request -> targeted clarification -> info supplied -> recommendations
def test_incomplete_then_complete_flow(env):
    env.queue += [interp("new_trip", {"destination": "ORD"}), interp("provide_information", {"origin": "BOS", "departure_date": "2026-12-15"})]
    r1 = send("I need to go to Chicago", employee_id=3, subject="Chicago")
    assert r1.action == "ask_missing_information"
    assert last_ctx(env)["missing_fields"] == ["origin", "departure_date"]
    trip = q("SELECT * FROM trips WHERE id = ?", 7)[0]
    assert trip["destination"] == "ORD" and trip["origin"] is None
    r2 = send("From Boston on Dec 15", thread_id=r1.thread_id)
    assert r2.action == "propose_options"
    ctx = last_ctx(env)
    assert [o["option_number"] for o in ctx["options"]] == [1, 2] and ctx["options"][0]["classification"] == "compliant"
    assert q("SELECT flight_ids_json FROM proposals WHERE trip_id = 7")[0]["flight_ids_json"] == "[13, 11]"
    assert q("SELECT status FROM trips WHERE id = 7")[0]["status"] == "options_proposed"
    msgs = q("SELECT direction FROM messages WHERE thread_id = ? ORDER BY id", r1.thread_id)
    assert [m["direction"] for m in msgs] == ["inbound", "outbound", "inbound", "outbound"]
    assert q("SELECT COUNT(*) n FROM bookings")[0]["n"] == 1  # only the seeded one


# 3: explicit authorization books the best compliant flight
def test_explicit_booking_authorization_books(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"}, authorizes=True)]
    seats = q("SELECT available_seats s FROM flights WHERE id = 13")[0]["s"]
    r = send("Book the cheapest BOS-ORD flight on Dec 15", employee_id=3, subject="Book it")
    assert r.action == "booking_confirmed" and r.booking_id
    b = q("SELECT * FROM bookings WHERE id = ?", r.booking_id)[0]
    assert (b["flight_id"], b["booked_price"], b["status"]) == (13, 164, "confirmed")
    assert q("SELECT available_seats s FROM flights WHERE id = 13")[0]["s"] == seats - 1
    assert q("SELECT status FROM trips WHERE id = 7")[0]["status"] == "booked"
    assert last_ctx(env)["booking"]["confirmed"] is True
    # duplicate: a second authorization on the same trip never books again and leaves the reservation alone
    env.queue += [interp("confirm_booking", authorizes=True)]
    assert send("book it again", thread_id=r.thread_id).action == "propose_options"  # no flight named, no change asked: only alternatives
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 7")[0]["n"] == 1
    assert q("SELECT available_seats s FROM flights WHERE id = 13")[0]["s"] == seats - 1


# 4: "Option 2" resolves against the stored proposal (seeded thread 2: [AA177 #4, B6 915 #2, DL2417 #1])
def test_selection_resolves_against_previous_proposal(env):
    env.queue += [interp("select_flight", selected=2, authorizes=True)]
    r = send("Option 2 please", thread_id=2)
    assert r.action == "booking_confirmed"
    assert q("SELECT flight_id FROM bookings WHERE trip_id = 2")[0]["flight_id"] == 2
    prev = env.interpret_calls[0]["previous_proposal"]
    assert [(p["option_number"], p["flight_id"]) for p in prev] == [(1, 4), (2, 2), (3, 1)]


def test_hallucinated_flight_id_is_rejected(env):
    env.queue += [interp("select_flight", selected=999)]
    r = send("the 999 one", thread_id=2)
    assert r.action == "clarify_selection"
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 0
    env.queue += [interp("select_flight", selected=6)]  # a real flight, but not one that was proposed
    assert send("flight 6", thread_id=2).action == "clarify_selection"
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 0


# 5: constraint change preserves unrelated fields, bumps revision, re-evaluates
def test_constraint_change_preserves_other_fields(env):
    env.queue += [interp("modify_trip", hard={"latest_departure": "09:00"}, soft={"preferred_airlines": ["JetBlue"]})]
    send("Must leave by 9am; JetBlue if possible", thread_id=2)
    t = q("SELECT * FROM trips WHERE id = 2")[0]
    assert (t["origin"], t["destination"], t["cabin_preference"], t["revision"]) == ("BOS", "SFO", "economy", 2)
    import json
    prefs = json.loads(t["preferences_json"])
    assert prefs["notes"] == "Customer onsite in San Francisco" and prefs["hard"] == {"latest_departure": "09:00"}
    assert t["arrival_before"].endswith("18:00:00-08:00")
    ctx = last_ctx(env)
    assert ctx["trip"]["revision"] == 2
    assert all(o["departs"] for o in ctx["options"]) and ctx["options"][0]["airline"] == "JetBlue"
    # a second, unrelated update merges rather than overwrites; removal works
    env.queue += [interp("modify_trip", hard={"airlines_excluded": ["United"]}, removed=["hard.latest_departure"])]
    send("Drop the 9am limit, no United", thread_id=2)
    prefs = json.loads(q("SELECT preferences_json p FROM trips WHERE id = 2")[0]["p"])
    assert prefs["hard"] == {"airlines_excluded": ["United"]} and prefs["soft"] == {"preferred_airlines": ["JetBlue"]}
    assert q("SELECT revision r FROM trips WHERE id = 2")[0]["r"] == 3


def test_unchanged_constraints_keep_revision(env):
    env.queue += [interp("provide_information")]
    send("just checking", thread_id=2)
    assert q("SELECT revision r FROM trips WHERE id = 2")[0]["r"] == 1


def test_selection_ignored_when_constraints_change_in_same_email(env):
    env.queue += [interp("select_flight", {"departure_date": "2026-12-18"}, selected=2)]
    assert send("Option 2 but on the 18th", thread_id=2).action == "clarify_selection"
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 0


# 6: policy exceptions never book without approval; approval request goes to the manager outbox
def test_policy_exception_creates_pending_approval_not_booking(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    r = send("Book me BOS-ORD Thursday", employee_id=4, subject="Urgent")
    assert r.action == "approval_requested" and r.approval_id and r.booking_id is None
    assert q("SELECT COUNT(*) n FROM bookings")[0]["n"] == 1  # only the seeded booking
    ap = q("SELECT * FROM approvals WHERE id = ?", r.approval_id)[0]
    assert (ap["status"], ap["approver_id"], ap["flight_id"]) == ("pending", 1, 18)
    assert q("SELECT status FROM trips WHERE id = ?", r.trip_id)[0]["status"] == "awaiting_approval"
    box = q("SELECT * FROM outbox")[0]
    assert box["recipient"] == "maria.chen@acme-corp.example" and f"APPROVE {ap['id']}" in box["body"] and f"REJECT {ap['id']}" in box["body"]
    assert [c["action"] for c in env.contexts] == ["manager_approval_request", "approval_requested"]  # manager first
    assert "7 days" in " ".join(env.contexts[0]["approval"]["exceptions"])
    assert env.contexts[0]["required_text"] == [f"To approve, reply with exactly: APPROVE {ap['id']}", f"To reject, reply with exactly: REJECT {ap['id']}"]
    # asking again does not create a second request
    env.queue += [interp("confirm_booking", authorizes=True)]
    assert send("any update?", thread_id=r.thread_id).action == "approval_already_pending"
    assert q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 1


def test_exception_proposed_without_authorization_then_selected(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"})]
    r = send("BOS to ORD on the 10th", employee_id=4, subject="Urgent 2")
    assert r.action == "propose_exception" and last_ctx(env)["options"][0]["requires_manager_approval"]
    assert q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 0
    env.queue += [interp("select_flight", selected=18, authorizes=True)]
    r2 = send("Option 1", thread_id=r.thread_id)
    assert r2.action == "approval_requested" and q("SELECT COUNT(*) n FROM bookings")[0]["n"] == 1


# 7: no viable flights
def test_no_viable_flights_explained(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "SFO", "departure_date": "2026-12-17", "arrival_before": "2026-12-17T08:00"})]
    r = send("land before 8am", employee_id=6, subject="Early")
    assert r.action == "explain_no_viable_flights"
    assert last_ctx(env)["reasons"] and q("SELECT arrival_before a FROM trips WHERE id = 7")[0]["a"] == "2026-12-17T08:00:00-08:00"


def test_unsupported_airport_asks_clarification(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "XYZ", "departure_date": "2026-12-15"})]
    r = send("to Xyzzy", employee_id=3, subject="x")
    assert r.action == "clarify_request" and "unsupported_airport:XYZ" in last_ctx(env)["issues"][0]
    assert q("SELECT destination d FROM trips WHERE id = 7")[0]["d"] is None


def test_booked_trip_is_preserved_on_modification_request(env):
    env.queue += [interp("modify_trip", {"departure_date": "2026-12-23"})]
    assert send("move my flight a day later", thread_id=3).action == "explain_no_viable_flights"  # explores only; nothing changes
    t = q("SELECT departure_date d, revision r FROM trips WHERE id = 3")[0]
    assert t["d"] == "2026-12-23" and t["r"] == 3  # constraints changed -> new revision; reservation untouched
    assert q("SELECT status FROM bookings WHERE trip_id = 3")[0]["status"] == "confirmed"


# booking service safety
def test_booking_requires_approval_for_exception_flight(env):
    from backend.database import get_db
    from backend.seed import demo_now
    from backend.services.booking import book_flight
    with get_db(immediate=True) as conn:  # trip 2: flight 1 ($389) needs approval (relative fare)
        res = book_flight(conn, 2, 1, demo_now())
    assert not res.success and res.reason == "approval_required"
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 0
    with get_db(immediate=True) as conn:
        res = book_flight(conn, 2, 7, demo_now())  # sold out
    assert not res.success and res.reason == "ineligible"


def test_sold_out_between_proposal_and_booking(env):
    from backend.database import get_db
    with get_db() as conn:
        conn.execute("UPDATE flights SET available_seats = 0 WHERE id = 2")
    env.queue += [interp("select_flight", selected=2, authorizes=True)]
    r = send("Option 2", thread_id=2)
    assert r.action == "booking_failed" and last_ctx(env)["booking"]["confirmed"] is False
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 0


# failure handling
def test_compose_failure_does_not_rebook(env, monkeypatch):
    env.queue += [interp("select_flight", selected=2, authorizes=True)]
    monkeypatch.setattr(llm, "compose_email", lambda ctx: (_ for _ in ()).throw(llm.LLMError("boom")))
    with pytest.raises(llm.LLMError):
        send("Option 2", thread_id=2)
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 1
    assert q("SELECT available_seats s FROM flights WHERE id = 2")[0]["s"] == 3
    err = [e for e in q("SELECT payload_json p FROM events WHERE event_type = 'agent.error'")]
    assert err and '"state_committed": true' in err[0]["p"]
    # the trip is now booked, so a follow-up never books again
    env.queue += [interp("select_flight", selected=2, authorizes=True)]
    monkeypatch.setattr(llm, "compose_email", env.compose_email)
    assert send("Option 2", thread_id=2).action == "booked_trip_status"  # already on that flight
    assert q("SELECT COUNT(*) n FROM bookings WHERE trip_id = 2")[0]["n"] == 1


def test_duplicate_external_id_is_ignored(env):
    env.queue += [interp("new_trip")]
    r1 = send("hello", employee_id=3, subject="dup", external_id="gmail-1")
    r2 = send("hello", thread_id=r1.thread_id, external_id="gmail-1")
    assert r2.duplicate and r2.inbound_message_id == r1.inbound_message_id
    assert q("SELECT COUNT(*) n FROM messages WHERE thread_id = ?", r1.thread_id)[0]["n"] == 2


def test_decision_history_events_and_api(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "api.db"))
    fake = FakeLLM()
    monkeypatch.setattr(llm, "interpret_email", fake.interpret_email)
    monkeypatch.setattr(llm, "compose_email", fake.compose_email)
    monkeypatch.setattr(llm, "ensure_configured", lambda: None)
    from backend.main import app
    with TestClient(app) as c:
        fake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"})]
        r = c.post("/api/threads", json={"employee_id": 3, "subject": "API test", "body": "Chicago please"})
        assert r.status_code == 200 and r.json()["action"] == "propose_options"
        tid = r.json()["trip_id"]
        types = [e["event_type"] for e in c.get(f"/api/trips/{tid}/events").json()]
        assert types == ["email.received", "agent.interpreted", "proposal.created", "agent.decision", "email.sent"]
        fake.queue += [interp("select_flight", selected=11, authorizes=True)]
        r = c.post(f"/api/threads/{r.json()['thread_id']}/emails", json={"body": "Option 2"})
        assert r.json()["action"] == "booking_confirmed"
        assert c.get(f"/api/trips/{tid}").json()["booking"]["flight_id"] == 11
        assert c.get("/api/employees").json()[0]["name"]
        assert c.post("/api/threads/999/emails", json={"body": "x"}).status_code == 404
        assert c.post("/api/threads/1/emails", json={"body": "  "}).status_code == 400


# 8: missing API key -> clear error, nothing persisted, no fake responses
def test_missing_api_key_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "nokey.db"))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    from backend.main import app
    with TestClient(app) as c:
        assert c.get("/health").json()["llm_configured"] is False
        before = q("SELECT COUNT(*) n FROM messages")[0]["n"]
        r = c.post("/api/threads/1/emails", json={"body": "hi"})
        assert r.status_code == 503 and r.json()["detail"]["code"] == "llm_not_configured"
        assert "OPENAI_API_KEY" in r.json()["detail"]["message"]
        assert q("SELECT COUNT(*) n FROM messages")[0]["n"] == before
    with pytest.raises(LLMConfigError):
        llm.interpret_email(email={}, trip_state={}, history=[], previous_proposal=None, supported_airports={},
                            email_time="2026-12-07T15:00:00Z", demo_clock="2026-12-07T15:00:00Z")


def test_real_llm_module_parses_structured_output_over_http(monkeypatch):
    """Exercise llm.interpret_email / compose_email through the real OpenAI SDK against a stubbed HTTP transport."""
    import json
    import httpx
    from openai import OpenAI

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        schema = payload["response_format"]["json_schema"]["name"]
        content = (EmailInterpretation(intent="new_trip", constraint_updates=ConstraintUpdates(destination="ORD"), summary="s").model_dump_json()
                   if schema == "EmailInterpretation" else ComposedEmail(subject="Hi", body="Body").model_dump_json())
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]})

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(llm, "_client", lambda: OpenAI(api_key="sk-test", http_client=httpx.Client(transport=httpx.MockTransport(handler))))
    out = llm.interpret_email(email={"sender": "a", "body": "to Chicago"}, trip_state={}, history=[], previous_proposal=None,
                              supported_airports={}, email_time="2026-12-07T15:00:00Z", demo_clock="2026-12-07T15:00:00Z")
    assert out.constraint_updates.destination == "ORD" and out.intent == "new_trip"
    assert llm.compose_email({"action": "x"}).subject == "Hi"
    assert seen[0]["model"] == "gpt-4.1-mini" and seen[0]["response_format"]["json_schema"]["strict"] is True
