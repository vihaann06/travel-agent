"""Sprint 4: manager approval lifecycle, reservation changes, cancellation, failure handling (mocked LLM)."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.database import get_db
from backend.seed import demo_now
from backend.services import approvals, booking, llm, workflow
from backend.services.approvals import parse_manager_command
from test_workflow import FakeLLM, env, interp, q, send  # noqa: F401  (env is a pytest fixture)

MARIA, DAVID = "maria.chen@acme-corp.example", "david.okafor@acme-corp.example"


def mgr(body, sender=MARIA, trip_id=None):
    return workflow.handle_manager_email(sender=sender, body=body, trip_id=trip_id)


def request_approval(env):
    """Marcus (manager Maria) authorizes a last-minute BOS->ORD flight: no compliant option -> approval for flight 18 ($388)."""
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    r = send("Please book BOS to ORD on the 10th", employee_id=4, subject="Urgent")
    assert r.action == "approval_requested"
    return r


def bookings(trip_id):
    return q("SELECT * FROM bookings WHERE trip_id = ? ORDER BY id", trip_id)


def approval(aid):
    return q("SELECT * FROM approvals WHERE id = ?", aid)[0]


# ---- 1. approve -> booking
def test_manager_approves_and_booking_is_created(env):
    r = request_approval(env)
    ap = approval(r.approval_id)
    assert ap["authorization_json"] and ap["approved_price_cents"] == 38800 and json.loads(ap["exceptions_json"])[0]["rule_id"] == "advance_booking_approval"
    seats = q("SELECT available_seats s FROM flights WHERE id = 18")[0]["s"]
    out = mgr(f"APPROVE {r.approval_id}", trip_id=r.trip_id)
    assert out.action == "approval_approved" and out.booking_id
    b = bookings(r.trip_id)
    assert [(x["flight_id"], x["status"]) for x in b] == [(18, "confirmed")]
    assert approval(r.approval_id)["status"] == "approved" and approval(r.approval_id)["executed_booking_id"] == b[0]["id"]
    assert q("SELECT available_seats s FROM flights WHERE id = 18")[0]["s"] == seats - 1
    assert q("SELECT status FROM trips WHERE id = ?", r.trip_id)[0]["status"] == "booked"
    ctx = env.contexts[-1]
    assert ctx["action"] == "booking_confirmed" and ctx["booking"]["confirmed"] and ctx["approved_by_manager"] == "Maria Chen"
    types = [e["event_type"] for e in q("SELECT event_type FROM events ORDER BY id")]
    assert "approval.approved" in types and "booking.confirmed" in types and "manager.email_received" in types
    assert q("SELECT direction FROM messages WHERE thread_id = ? ORDER BY id DESC LIMIT 1", r.thread_id)[0]["direction"] == "outbound"


# ---- 2. reject -> no booking
def test_manager_rejects_no_booking(env):
    r = request_approval(env)
    out = mgr(f"reject {r.approval_id}.")
    assert out.action == "approval_rejected"
    assert bookings(r.trip_id) == [] and approval(r.approval_id)["status"] == "rejected"
    ctx = env.contexts[-1]
    assert ctx["action"] == "approval_rejected" and ctx["options"] and ctx["original_reservation_intact"] is False
    assert q("SELECT status FROM trips WHERE id = ?", r.trip_id)[0]["status"] == "options_proposed"
    assert mgr(f"APPROVE {r.approval_id}").reason == "not_pending"  # a rejection is final


# ---- 3. authorization of the sender and trip
def test_unauthorized_sender_cannot_approve(env):
    r = request_approval(env)
    n = len(env.contexts)
    for sender in (DAVID, "marcus.reyes@acme-corp.example", "evil@example.com"):
        out = mgr(f"APPROVE {r.approval_id}", sender=sender)
        assert out.action == "manager_command_refused" and out.reason == "unauthorized_sender"
    assert approval(r.approval_id)["status"] == "pending" and bookings(r.trip_id) == [] and len(env.contexts) == n
    assert mgr(f"APPROVE {r.approval_id}", trip_id=1).reason == "wrong_trip"
    assert mgr("APPROVE 9999").reason == "approval_not_found"
    assert bookings(r.trip_id) == []


def test_command_parsing_is_strict():
    assert parse_manager_command("APPROVE 4") == ("APPROVE", 4)
    assert parse_manager_command("Thanks!\n\napprove #4.\n> To approve, reply with exactly: APPROVE 9") == ("APPROVE", 4)
    assert parse_manager_command("I do not approve 4") == "no_command"
    assert parse_manager_command("APPROVE 4 or REJECT 4") == "no_command"
    assert parse_manager_command("APPROVE 4\nREJECT 4") == "ambiguous_command"


# ---- 4. stale / duplicate approvals
def test_duplicate_approval_does_not_double_book(env):
    r = request_approval(env)
    seats = q("SELECT available_seats s FROM flights WHERE id = 18")[0]["s"]
    assert mgr(f"APPROVE {r.approval_id}").action == "approval_approved"
    again = mgr(f"APPROVE {r.approval_id}")
    assert again.action == "manager_command_refused" and again.reason == "not_pending"
    assert len(bookings(r.trip_id)) == 1 and q("SELECT available_seats s FROM flights WHERE id = 18")[0]["s"] == seats - 1


def test_constraint_change_voids_pending_approval(env):
    r = request_approval(env)
    env.queue += [interp("modify_trip", hard={"latest_departure": "23:00"})]
    send("Nothing after 11pm please", thread_id=r.thread_id)
    ap = approval(r.approval_id)
    assert ap["status"] == "invalidated" and ap["invalidated_reason"] == "trip_revision_changed"
    out = mgr(f"APPROVE {r.approval_id}")
    assert out.action == "manager_command_refused" and bookings(r.trip_id) == []


# ---- 5. changed terms invalidate the approval
def test_changed_fare_invalidates_approval(env):
    r = request_approval(env)
    with get_db() as conn:
        conn.execute("UPDATE flights SET price = 420 WHERE id = 18")
    out = mgr(f"APPROVE {r.approval_id}")
    assert out.action == "approval_invalidated" and out.reason == "fare_changed"
    assert bookings(r.trip_id) == [] and approval(r.approval_id)["status"] == "invalidated"
    ctx = env.contexts[-1]
    assert ctx["action"] == "approval_invalidated" and ctx["approved_price_cents"] == 38800 and ctx["current_price_cents"] == 42000


def test_changed_exceptions_invalidate_approval(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"})]
    r = send("BOS-ORD the 10th", employee_id=4, subject="Urgent")
    assert r.action == "propose_exception"  # proposal order [18, 17]
    env.queue += [interp("select_flight", selected=17, authorizes=True)]
    r2 = send("Book option 2", thread_id=r.thread_id)
    assert r2.action == "approval_requested"
    with get_db() as conn:  # the cheaper flight gets much cheaper -> flight 17 now also breaks the relative-fare rule
        conn.execute("UPDATE flights SET price = 300 WHERE id = 18")
    out = mgr(f"APPROVE {r2.approval_id}")
    assert out.action == "approval_invalidated" and out.reason == "exceptions_changed"
    assert bookings(r.trip_id) == []


def test_approval_cannot_bypass_hard_constraints(env):
    r = request_approval(env)
    with get_db() as conn:
        conn.execute("UPDATE flights SET available_seats = 0 WHERE id = 18")  # sold out after approval was requested
    out = mgr(f"APPROVE {r.approval_id}")
    assert out.action == "approval_invalidated" and out.reason == "flight_no_longer_eligible"
    assert bookings(r.trip_id) == []


def test_legacy_approval_without_authorization_is_not_executable(env):
    with get_db() as conn:  # shaped like a Sprint 3 approval: no authorization context, no snapshot
        conn.execute("INSERT INTO approvals (trip_id, trip_revision, flight_id, approver_id, status, reason, created_at) "
                     "VALUES (2, 1, 1, 1, 'pending', 'legacy', '2026-12-05T00:00:00Z')")
        aid = conn.execute("SELECT MAX(id) FROM approvals").fetchone()[0]
    out = mgr(f"APPROVE {aid}")
    assert out.action == "approval_needs_reconfirmation" and out.reason == "missing_employee_authorization"
    assert bookings(2) == [] and approval(aid)["status"] == "invalidated"
    assert env.contexts[-1]["action"] == "approval_needs_reconfirmation"


# ---- 6. mentioning a flight is not authorization
def test_mentioning_a_flight_never_books(env):
    env.queue += [interp("select_flight", selected=2, authorizes=False)]
    r = send("What about option 2?", thread_id=2)
    assert r.action == "option_details" and bookings(2) == []
    ctx = env.contexts[-1]
    assert ctx["options"][0]["flight_id"] == 2 and ctx["options"][0]["option_number"] == 2
    env.queue += [interp("select_flight", selected=2, authorizes=False)]
    assert send("Tell me more about option 2", thread_id=2).action == "option_details" and bookings(2) == []
    env.queue += [interp("select_flight", selected=2, authorizes=True)]
    assert send("Please book option 2", thread_id=2).action == "booking_confirmed" and len(bookings(2)) == 1


# ---- 7/8/9. reservation changes
def modify(env, **kw):
    env.queue += [interp("modify_trip", authorizes=kw.pop("authorizes", False), **kw)]
    return send("change please", thread_id=3)


def test_compliant_replacement_is_atomic(env):
    old_seats, new_seats = (q("SELECT available_seats s FROM flights WHERE id = ?", f)[0]["s"] for f in (20, 22))
    r = modify(env, soft={"preferred_airlines": ["Delta"]}, authorizes=True)
    assert r.action == "replacement_confirmed"
    b = bookings(3)
    assert [(x["flight_id"], x["status"]) for x in b] == [(20, "replaced"), (22, "confirmed")]
    assert b[0]["replaced_by_booking_id"] == b[1]["id"] and b[1]["replaces_booking_id"] == b[0]["id"]
    change = json.loads(b[1]["change_json"])
    assert (change["original_fare_cents"], change["new_fare_cents"], change["incremental_cost_cents"]) == (54800, 58400, 3600)
    assert q("SELECT available_seats s FROM flights WHERE id = 20")[0]["s"] == old_seats + 1
    assert q("SELECT available_seats s FROM flights WHERE id = 22")[0]["s"] == new_seats - 1
    ctx = env.contexts[-1]
    assert ctx["replacement"]["incremental_cost"] == "+$36.00" and ctx["booking"]["confirmed"] and ctx["current_reservation"]["flight"]["flight_id"] == 22
    assert q("SELECT revision r FROM trips WHERE id = 3")[0]["r"] == 2  # soft-only change: not a material revision


def test_soft_changes_keep_selection_valid_but_hard_changes_do_not(env):
    env.queue += [interp("select_flight", {"cabin_preference": "economy"}, selected=2, authorizes=True)]  # stray soft update from the LLM
    assert send("please book option 2", thread_id=2).action == "booking_confirmed"
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-15"})]
    r = send("chicago", employee_id=3, subject="x")
    env.queue += [interp("select_flight", hard={"latest_departure": "10:00"}, selected=13, authorizes=True)]
    assert send("book option 1 but before 10am", thread_id=r.thread_id).action == "clarify_selection"  # hard change -> new revision


def test_exploring_alternatives_leaves_reservation_alone(env):
    r = modify(env, soft={"preferred_airlines": ["Delta"]}, authorizes=False)
    assert r.action == "propose_options"
    assert [(x["flight_id"], x["status"]) for x in bookings(3)] == [(20, "confirmed")]
    ctx = env.contexts[-1]
    assert ctx["is_replacement"] and ctx["current_reservation"]["status"] == "confirmed"
    assert all("incremental_cost_vs_current_reservation" in o for o in ctx["options"])


def test_replacement_needing_approval_keeps_original_until_approved(env):
    r = modify(env, hard={"airlines_allowed": ["Aer Lingus"]}, authorizes=True)  # only EI 106 ($790, +$242): rebooking exception
    assert r.action == "approval_requested"
    ap = approval(r.approval_id)
    assert ap["kind"] == "replacement" and ap["replaces_booking_id"] == 1 and ap["approver_id"] == 2
    assert [(x["flight_id"], x["status"]) for x in bookings(3)] == [(20, "confirmed")]
    assert q("SELECT status FROM trips WHERE id = 3")[0]["status"] == "booked"
    mctx = next(c for c in env.contexts if c["action"] == "manager_approval_request")
    assert mctx["approval"]["incremental_cost"] == "+$242.00" and mctx["approval"]["original_fare"] == "$548.00"
    assert env.contexts[-1]["original_reservation_remains_active"] is True
    out = mgr(f"APPROVE {r.approval_id}", sender=DAVID, trip_id=3)
    assert out.action == "approval_approved"
    assert [(x["flight_id"], x["status"]) for x in bookings(3)] == [(20, "replaced"), (24, "confirmed")]
    assert env.contexts[-1]["action"] == "replacement_confirmed"


def test_rejected_replacement_preserves_reservation(env):
    r = modify(env, hard={"airlines_allowed": ["Aer Lingus"]}, authorizes=True)
    assert mgr(f"REJECT {r.approval_id}", sender=DAVID).action == "approval_rejected"
    assert [(x["flight_id"], x["status"]) for x in bookings(3)] == [(20, "confirmed")]
    assert env.contexts[-1]["original_reservation_intact"] is True


def test_failed_replacement_leaves_original_intact(env, monkeypatch):
    snapshot = lambda: (q("SELECT id, status, replaced_by_booking_id FROM bookings"), q("SELECT id, available_seats FROM flights ORDER BY id"),
                        q("SELECT status FROM trips WHERE id = 3"))
    before = snapshot()
    # (a) failure in the middle of the swap: after the original was marked replaced and the new row inserted
    with monkeypatch.context() as m:
        m.setattr(booking, "_restore_seat", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk on fire")))
        with get_db(immediate=True) as conn:
            res = booking.replace_booking(conn, 3, 22, demo_now(), expected_booking_id=1)
    assert not res.success and res.reason == "execution_error" and snapshot() == before
    # (b) stale expectation / sold out / ineligible: nothing changes either
    with get_db(immediate=True) as conn:
        assert booking.replace_booking(conn, 3, 22, demo_now(), expected_booking_id=999).reason == "original_booking_changed"
        assert booking.replace_booking(conn, 3, 20, demo_now(), expected_booking_id=1).reason == "same_flight"
        conn.execute("UPDATE flights SET available_seats = 0 WHERE id = 22")
        assert booking.replace_booking(conn, 3, 22, demo_now(), expected_booking_id=1).reason == "ineligible"
        assert booking.replace_booking(conn, 3, 19, demo_now(), expected_booking_id=1).success  # control: a valid replacement still works
    assert [x["status"] for x in bookings(3)] == ["replaced", "confirmed"]


def test_no_viable_replacement_preserves_reservation(env):
    r = modify(env, hard={"airlines_allowed": ["Nonexistent Air"]}, authorizes=True)
    assert r.action == "explain_no_viable_flights" and env.contexts[-1]["original_reservation_intact"] is True
    assert [(x["flight_id"], x["status"]) for x in bookings(3)] == [(20, "confirmed")]


# ---- 10. cancellation
def test_cancellation_updates_booking_and_inventory_idempotently(env):
    seats = q("SELECT available_seats s FROM flights WHERE id = 20")[0]["s"]
    env.queue += [interp("cancel_trip", authorizes_cancellation=False)]  # hypothetical question
    assert send("What would happen if I cancelled?", thread_id=3).action == "cancellation_confirmation_needed"
    assert bookings(3)[0]["status"] == "confirmed"
    env.queue += [interp("cancel_trip", authorizes_cancellation=True)]
    assert send("Please cancel my trip", thread_id=3).action == "cancellation_confirmed"
    assert [x["status"] for x in bookings(3)] == ["cancelled"] and bookings(3)[0]["closed_at"]
    assert q("SELECT available_seats s FROM flights WHERE id = 20")[0]["s"] == seats + 1
    assert q("SELECT status FROM trips WHERE id = 3")[0]["status"] == "cancelled"
    c = env.contexts[-1]["cancellation"]
    assert c["confirmed"] and c["refund"] == "$548.00" and "no cancellation fee" in c["refund_note"]
    env.queue += [interp("cancel_trip", authorizes_cancellation=True)]
    send("Please cancel my trip", thread_id=3)
    assert env.contexts[-1]["cancellation"]["already_cancelled"] is True
    assert q("SELECT available_seats s FROM flights WHERE id = 20")[0]["s"] == seats + 1  # no double restore
    env.queue += [interp("new_trip", {"destination": "ORD"})]
    assert send("actually book me something", thread_id=3).action == "trip_already_cancelled"


def test_cancellation_voids_pending_approval_and_proposals(env):
    r = request_approval(env)
    env.queue += [interp("cancel_trip", authorizes_cancellation=True)]
    send("cancel it", thread_id=r.thread_id)
    assert approval(r.approval_id)["status"] == "invalidated" and approval(r.approval_id)["invalidated_reason"] == "trip_cancelled"
    assert mgr(f"APPROVE {r.approval_id}").reason == "not_pending" and bookings(r.trip_id) == []


# ---- 11. ambiguous dates
def test_vague_dates_are_not_accepted(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD"})]
    r = send("I need to go to Chicago sometime next week", employee_id=3, subject="vague")
    assert r.action == "ask_missing_information" and env.contexts[-1]["missing_fields"] == ["departure_date"]
    # even if the model guessed a date, a non-"specific" certainty is rejected deterministically
    env.queue += [interp("provide_information", {"departure_date": "2026-12-14"})]
    env.queue[-1].date_certainty = "vague"
    r2 = send("sometime next week", thread_id=r.thread_id)
    assert r2.action == "clarify_request" and "vague_departure_date" in env.contexts[-1]["issues"][0]
    assert q("SELECT departure_date d FROM trips WHERE id = ?", r.trip_id)[0]["d"] is None
    env.queue += [interp("provide_information", {"departure_date": "2026-12-15"})]  # "next Tuesday": specific
    assert send("next Tuesday", thread_id=r.thread_id).action == "propose_options"


# ---- manager communication failures
def test_manager_email_failure_is_exposed_and_retryable(env, monkeypatch):
    real = env.compose_email

    def flaky(ctx):
        if ctx["action"] == "manager_approval_request":
            raise llm.LLMError("manager compose down")
        return real(ctx)

    monkeypatch.setattr(llm, "compose_email", flaky)
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    r = send("book it", employee_id=4, subject="Urgent")
    assert r.action == "approval_requested" and r.outbox_ids == []
    ap = approval(r.approval_id)
    assert ap["status"] == "pending" and ap["manager_email_status"] == "failed"
    ctx = env.contexts[-1]
    assert ctx["action"] == "approval_recorded_manager_not_yet_notified" and ctx["manager_notified"] is False
    failed = q("SELECT * FROM communications WHERE status = 'failed'")
    assert len(failed) == 1 and failed[0]["kind"] == "manager_approval_request" and "manager compose down" in failed[0]["error"]
    assert q("SELECT COUNT(*) n FROM outbox")[0]["n"] == 0 and bookings(r.trip_id) == []
    monkeypatch.setattr(llm, "compose_email", real)
    assert workflow.retry_communication(failed[0]["id"]).status == "sent"
    assert approval(r.approval_id)["manager_email_status"] == "queued" and q("SELECT COUNT(*) n FROM outbox")[0]["n"] == 1
    assert q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 1 and bookings(r.trip_id) == []
    assert workflow.retry_communication(failed[0]["id"]).status == "sent" and q("SELECT COUNT(*) n FROM outbox")[0]["n"] == 1  # idempotent


def test_employee_notification_failure_after_approval_is_retryable(env, monkeypatch):
    r = request_approval(env)
    real = env.compose_email
    monkeypatch.setattr(llm, "compose_email", lambda ctx: (_ for _ in ()).throw(llm.LLMError("down")))
    with pytest.raises(llm.LLMError):
        mgr(f"APPROVE {r.approval_id}")
    assert len(bookings(r.trip_id)) == 1  # the approved booking stands
    monkeypatch.setattr(llm, "compose_email", real)
    failed = q("SELECT id FROM communications WHERE status = 'failed'")[0]["id"]
    workflow.retry_communication(failed)
    assert len(bookings(r.trip_id)) == 1 and env.contexts[-1]["action"] == "booking_confirmed"


# ---- API + data exposure
def test_api_exposes_approvals_history_and_manager_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "api.db"))
    fake = FakeLLM()
    monkeypatch.setattr(llm, "interpret_email", fake.interpret_email)
    monkeypatch.setattr(llm, "compose_email", fake.compose_email)
    monkeypatch.setattr(llm, "ensure_configured", lambda: None)
    from backend.main import app
    with TestClient(app) as c:
        fake.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
        r = c.post("/api/threads", json={"employee_id": 4, "subject": "Urgent", "body": "book it"}).json()
        trip = c.get(f"/api/trips/{r['trip_id']}").json()
        a = trip["approvals"][0]
        assert (a["status"], a["approver_email"], a["flight"]["id"], a["employee_authorized"], a["manager_email_status"]) == ("pending", MARIA, 18, True, "queued")
        assert "manager_approval_request" in a["manager_email"]["body"] and a["exceptions"][0]["rule_id"] == "advance_booking_approval"
        bad = c.post("/api/manager-emails", json={"sender": DAVID, "body": f"APPROVE {a['id']}", "trip_id": r["trip_id"]}).json()
        assert bad["action"] == "manager_command_refused"
        ok = c.post("/api/manager-emails", json={"sender": MARIA, "body": f"APPROVE {a['id']}", "trip_id": r["trip_id"]}).json()
        assert ok["action"] == "approval_approved"
        trip = c.get(f"/api/trips/{r['trip_id']}").json()
        assert trip["booking"]["flight_id"] == 18 and trip["approvals"][0]["status"] == "approved" and len(trip["bookings"]) == 1
        t3 = c.get("/api/trips/3").json()
        assert [b["status"] for b in t3["bookings"]] == ["confirmed"] and c.get("/api/trips/3/communications").json() == []
        assert c.post("/api/communications/999/retry").status_code == 404


def test_migration_preserves_existing_rows(tmp_path, monkeypatch):
    """A Sprint-3-shaped database (old CHECK constraints) is upgraded in place, keeping data, with a backup copy."""
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT, email TEXT UNIQUE, manager_id INTEGER);
        CREATE TABLE trips (id INTEGER PRIMARY KEY, employee_id INTEGER, status TEXT, revision INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE flights (id INTEGER PRIMARY KEY);
        CREATE TABLE bookings (id INTEGER PRIMARY KEY, trip_id INTEGER NOT NULL REFERENCES trips(id), flight_id INTEGER NOT NULL REFERENCES flights(id),
            booked_price REAL NOT NULL, status TEXT NOT NULL CHECK (status IN ('confirmed','cancelled')), created_at TEXT NOT NULL);
        CREATE TABLE approvals (id INTEGER PRIMARY KEY, trip_id INTEGER NOT NULL REFERENCES trips(id), trip_revision INTEGER NOT NULL,
            flight_id INTEGER NOT NULL REFERENCES flights(id), approver_id INTEGER NOT NULL REFERENCES employees(id),
            status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected')), reason TEXT, created_at TEXT NOT NULL);
        INSERT INTO employees VALUES (1,'M','m@x',NULL); INSERT INTO trips VALUES (1,1,'booked',1,'t','t'); INSERT INTO flights VALUES (5);
        INSERT INTO bookings VALUES (1,1,5,100,'confirmed','t'); INSERT INTO approvals VALUES (1,1,1,5,1,'pending','r','t');
    """)
    c.commit(); c.close()
    monkeypatch.setenv("DATABASE_PATH", str(db))
    from backend.database import _migrate_to_sprint4
    _migrate_to_sprint4(db)
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, booked_price, status, replaces_booking_id FROM bookings").fetchall() == [(1, 100.0, "confirmed", None)]
    assert c.execute("SELECT id, status, manager_email_status, authorization_json FROM approvals").fetchall() == [(1, "pending", "queued", None)]
    c.execute("UPDATE bookings SET status = 'replaced'")  # new CHECK values are accepted
    c.close()
    assert (tmp_path / "old.pre-sprint4.db").exists()
