"""Sprint 5: proactive flight-disruption handling (mocked LLM)."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.database import get_db
from backend.services import llm, workflow
from backend.services.disruptions import DisruptionEvent, handle_flight_disruption
from test_workflow import FakeLLM, env, interp, q, send  # noqa: F401

DAVID = "david.okafor@acme-corp.example"


def cancel(flight_id, event_id=None):
    return handle_flight_disruption(DisruptionEvent(event_id=event_id or f"evt-cancel-{flight_id}", flight_id=flight_id, type="cancellation"))


def delay(flight_id, minutes, event_id=None):
    return handle_flight_disruption(DisruptionEvent(event_id=event_id or f"evt-delay-{flight_id}-{minutes}", flight_id=flight_id, type="delay", delay_minutes=minutes))


def flight(fid):
    return q("SELECT * FROM flights WHERE id = ?", fid)[0]


def bookings(trip_id):
    return q("SELECT * FROM bookings WHERE trip_id = ? ORDER BY id", trip_id)


def statuses(trip_id):
    return [(b["flight_id"], b["status"]) for b in bookings(trip_id)]


def last_ctx(env, action=None):
    return next(c for c in reversed(env.contexts) if action is None or c["action"] == action)


# Demo (Elena, trip 3, VS 4 #20 at $548). Replacements verified from data, not assumed:
#   DL 1 #22 $584 (+$36) and BA 112 #19 $612 (+$64) are compliant; EI 106 #24 $790 (+$242) and BA 178 #21 need approval.

def test_cancellation_identifies_and_notifies_affected_travelers(env):
    r = cancel(20)
    assert r.flight_status == "cancelled" and flight(20)["status"] == "cancelled"
    assert (r.affected_count, r.notified_count, r.failed_notifications, r.recoveries_started) == (1, 1, 0, 1)
    t = r.affected_trips[0]
    assert (t.trip_id, t.thread_id, t.employee_name, t.impact, t.action) == (3, 3, "Elena Petrova", "cancelled", "disruption_replacement_options")
    msg = q("SELECT direction, body FROM messages WHERE thread_id = 3 ORDER BY id DESC LIMIT 1")[0]
    assert msg["direction"] == "outbound" and msg["body"].startswith("[disruption_replacement_options]")  # proactive: no inbound email involved
    ctx = last_ctx(env)
    assert ctx["disruption"]["event_type"] == "cancellation" and ctx["disruption"]["original_flight_usable"] is False
    assert ctx["current_reservation"]["usable"] is False and ctx["current_reservation"]["status"] == "flight_cancelled_reservation_not_usable"
    assert [(o["flight_id"], o["option_number"], o["classification"], o["incremental_cost_vs_current_reservation"]) for o in ctx["options"]] == \
        [(22, 1, "compliant", "+$36.00"), (19, 2, "compliant", "+$64.00")]
    assert ctx["disruption"]["advance_booking_rule"].startswith("waived")
    assert statuses(3) == [(20, "confirmed")]  # nothing is rebooked automatically
    assert json.loads(q("SELECT flight_ids_json j FROM proposals WHERE trip_id = 3 ORDER BY id DESC LIMIT 1")[0]["j"]) == [22, 19]
    types = [e["event_type"] for e in q("SELECT event_type FROM events ORDER BY id")]
    assert {"flight.disruption", "disruption.detected", "proposal.created", "agent.decision", "email.sent"} <= set(types)
    assert q("SELECT status, impact FROM recoveries")[0] == {"status": "open", "impact": "cancelled"}


def test_employee_reply_completes_replacement_and_links_disruption(env):
    cancel(20)
    seats20, seats22 = flight(20)["available_seats"], flight(22)["available_seats"]
    env.queue += [interp("select_flight", selected=22, authorizes=True)]
    assert send("Please book the first alternative.", thread_id=3).action == "replacement_confirmed"
    assert statuses(3) == [(20, "replaced"), (22, "confirmed")]
    new = bookings(3)[1]
    change = json.loads(new["change_json"])
    assert change["involuntary"] is True and change["disruption_id"] == 1 and change["recovery_id"] == 1 and change["incremental_cost_cents"] == 3600
    assert flight(20)["available_seats"] == seats20  # cancelled flight's inventory is not restored
    assert flight(22)["available_seats"] == seats22 - 1
    assert q("SELECT status, resolution, resolution_booking_id FROM recoveries")[0] == {"status": "resolved", "resolution": "replaced", "resolution_booking_id": new["id"]}
    ctx = last_ctx(env)
    assert ctx["action"] == "replacement_confirmed" and ctx["booking"]["confirmed"] and ctx["disruption"]["recovery_status"] == "resolved"
    assert ctx["replacement"]["incremental_cost"] == "+$36.00"


def test_asking_about_an_alternative_does_not_book(env):
    cancel(20)
    env.queue += [interp("select_flight", selected=19, authorizes=False)]
    assert send("What about the second one?", thread_id=3).action == "option_details"
    assert statuses(3) == [(20, "confirmed")] and q("SELECT status FROM recoveries")[0]["status"] == "open"


def test_delay_violating_deadline_triggers_replacement_recommendations(env):
    r = delay(20, 200)  # arrives 12:45 GMT, after the 12:00 GMT deadline (and now departs after midnight)
    f = flight(20)
    assert f["status"] == "delayed" and f["departure_time"] == "2026-12-23T00:50:00-05:00" and f["arrival_time"] == "2026-12-23T12:45:00+00:00"
    t = r.affected_trips[0]
    assert (t.impact, t.action, r.recoveries_started, r.schedule_updates) == ("delay_violates_constraints", "disruption_replacement_options", 1, 0)
    d = last_ctx(env)["disruption"]
    assert d["event_type"] == "delay" and d["delay_minutes"] == 200 and d["original_flight_usable"] is True
    assert "arrival" in " ".join(d["requirement_violations"]).lower() or "deadline" in " ".join(d["requirement_violations"]).lower()
    assert d["previous_arrival"] != d["new_arrival"] and last_ctx(env)["options"]


def test_delay_preserving_constraints_sends_schedule_update_only(env):
    r = delay(20, 20)
    f = flight(20)
    assert (f["departure_time"], f["arrival_time"], f["status"]) == ("2026-12-22T21:50:00-05:00", "2026-12-23T09:45:00+00:00", "delayed")
    assert (r.schedule_updates, r.recoveries_started, r.notified_count) == (1, 0, 1)
    ctx = last_ctx(env)
    assert ctx["action"] == "flight_delay_schedule_update" and ctx["disruption"]["original_flight_usable"] is True
    assert ctx["current_reservation"]["usable"] is True and "options" not in ctx
    assert statuses(3) == [(20, "confirmed")] and q("SELECT COUNT(*) n FROM recoveries")[0]["n"] == 0
    assert q("SELECT COUNT(*) n FROM proposals WHERE trip_id = 3")[0]["n"] == 0


def test_delay_acceptance_reply_closes_recovery_and_keeps_booking(env):
    delay(20, 200)
    env.queue += [interp("provide_information", accepts_disrupted_flight=True)]
    assert send("The delayed flight is fine.", thread_id=3).action == "disruption_resolved_keep_flight"
    assert statuses(3) == [(20, "confirmed")] and q("SELECT resolution FROM recoveries")[0]["resolution"] == "kept_delayed_flight"


def test_cancelled_flight_cannot_be_kept(env):
    cancel(20)
    env.queue += [interp("provide_information", accepts_disrupted_flight=True)]
    assert send("The cancelled flight is fine", thread_id=3).action != "disruption_resolved_keep_flight"
    assert q("SELECT status FROM recoveries")[0]["status"] == "open"


def test_relaxing_arrival_requirement_resolves_a_delay(env):
    delay(20, 200)
    env.queue += [interp("modify_trip", {"departure_date": "2026-12-23", "arrival_before": "2026-12-23T18:00"})]  # delay crossed midnight
    assert send("Leaving after midnight and arriving in the afternoon is fine.", thread_id=3).action == "disruption_resolved_keep_flight"
    assert q("SELECT resolution FROM recoveries")[0]["resolution"] == "constraints_adjusted" and statuses(3) == [(20, "confirmed")]


# ---- involuntary replacements are exempt from the advance-booking rule
def test_disruption_replacement_exempt_from_advance_booking_rule(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    r = send("Book BOS-ORD Thursday", employee_id=4, subject="Urgent")  # needs approval: booked < 7 days out
    workflow.handle_manager_email(sender="maria.chen@acme-corp.example", body=f"APPROVE {r.approval_id}")
    assert statuses(r.trip_id) == [(18, "confirmed")]
    out = cancel(18)
    assert out.recoveries_started == 1
    ctx = last_ctx(env)
    opt = ctx["options"][0]
    assert opt["flight_id"] == 17 and opt["classification"] == "compliant" and opt["requires_manager_approval"] is False  # voluntary change would need approval
    from backend.services.options import evaluate_trip_options
    with get_db() as conn:
        res = evaluate_trip_options(conn, r.trip_id)
        voluntary = evaluate_trip_options(conn, r.trip_id, mode="new_booking")
    assert res.mode == "disruption_replacement" and voluntary.compliant_options == [] and voluntary.approval_options[0].violated_rule_ids == ["advance_booking_approval"]
    adv = next(p for p in res.compliant_options[0].policy_results if p.rule_id == "advance_booking_approval")
    assert adv.result == "not_applicable"
    env.queue += [interp("select_flight", selected=17, authorizes=True)]
    assert send("Book option 1", thread_id=r.thread_id).action == "replacement_confirmed"
    assert statuses(r.trip_id) == [(18, "replaced"), (17, "confirmed")]


# ---- approval-required replacement: authorization, then manager approval, and the context persists
def _only_exception_alternatives(env):
    with get_db() as conn:
        conn.execute("UPDATE flights SET available_seats = 0 WHERE id IN (19, 22)")  # DL 1 and BA 112 sold out


def test_approval_required_replacement_needs_authorization_then_manager_approval(env):
    _only_exception_alternatives(env)
    seats20 = flight(20)["available_seats"]
    r = cancel(20)
    assert r.affected_trips[0].action == "disruption_exception_options"
    ctx = last_ctx(env)
    assert [o["flight_id"] for o in ctx["options"]] == [24, 21] and ctx["options"][0]["requires_manager_approval"]
    assert ctx["options"][0]["incremental_cost_vs_current_reservation"] == "+$242.00" and ctx["options"][0]["policy_exceptions"]
    assert q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 0  # no manager request before the employee authorizes
    env.queue += [interp("select_flight", selected=24, authorizes=False)]
    assert send("Tell me about option 1", thread_id=3).action == "option_details" and q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 0
    env.queue += [interp("select_flight", selected=24, authorizes=True)]
    r2 = send("Yes, please book option 1.", thread_id=3)
    assert r2.action == "approval_requested" and statuses(3) == [(20, "confirmed")]
    ap = q("SELECT * FROM approvals WHERE id = ?", r2.approval_id)[0]
    assert ap["kind"] == "replacement" and ap["status"] == "pending" and json.loads(ap["exceptions_json"])
    mctx = next(c for c in env.contexts if c["action"] == "manager_approval_request")
    assert mctx["disruption"]["event_type"] == "cancellation" and mctx["approval"]["incremental_cost"] == "+$242.00"
    assert all(e["rule_id"] != "advance_booking_approval" for e in json.loads(ap["exceptions_json"]))
    out = workflow.handle_manager_email(sender=DAVID, body=f"APPROVE {r2.approval_id}", trip_id=3)  # still disruption mode: revalidation passes
    assert out.action == "approval_approved" and statuses(3) == [(20, "replaced"), (24, "confirmed")]
    assert flight(20)["available_seats"] == seats20
    assert q("SELECT status FROM recoveries")[0]["status"] == "resolved"


def test_approval_required_replacement_cannot_be_booked_without_authorization(env):
    _only_exception_alternatives(env)
    cancel(20)
    from backend.services import booking
    from backend.seed import demo_now
    with get_db(immediate=True) as conn:
        assert booking.replace_booking(conn, 3, 24, demo_now(), expected_booking_id=1).reason == "approval_required"
    assert statuses(3) == [(20, "confirmed")]


def test_no_viable_alternatives_asks_to_adjust_requirements(env):
    with get_db() as conn:
        conn.execute("UPDATE flights SET available_seats = 0 WHERE id IN (19, 21, 22, 24)")
    r = cancel(20)
    assert r.affected_trips[0].action == "disruption_no_alternatives"
    ctx = last_ctx(env)
    assert ctx["reasons"] and "adjust" in ctx["required_next_action"] and "options" not in ctx
    assert statuses(3) == [(20, "confirmed")] and q("SELECT COUNT(*) n FROM approvals")[0]["n"] == 0
    # the employee relaxes the requirement ("arriving the following day is fine") and options appear
    env.queue += [interp("modify_trip", {"departure_date": "2026-12-23", "arrival_before": "2026-12-24T12:00"})]
    assert send("I'm okay arriving the following day.", thread_id=3).action == "propose_options"
    assert last_ctx(env)["options"][0]["flight_id"] == 23 and last_ctx(env)["disruption"]["involuntary_replacement"]


# ---- idempotency
def test_duplicate_disruption_events_do_not_duplicate_anything(env):
    r1 = delay(20, 200, event_id="evt-1")
    times = (flight(20)["departure_time"], flight(20)["arrival_time"])
    n = (q("SELECT COUNT(*) n FROM messages")[0]["n"], q("SELECT COUNT(*) n FROM communications")[0]["n"], q("SELECT COUNT(*) n FROM events")[0]["n"])
    r2 = delay(20, 200, event_id="evt-1")
    assert r2.duplicate and not r1.duplicate and r2.affected_count == r1.affected_count == 1
    assert (flight(20)["departure_time"], flight(20)["arrival_time"]) == times  # delay applied once
    assert (q("SELECT COUNT(*) n FROM messages")[0]["n"], q("SELECT COUNT(*) n FROM communications")[0]["n"], q("SELECT COUNT(*) n FROM events")[0]["n"]) == n
    c1 = cancel(20, event_id="evt-2")  # a different event on a flight that already has an open recovery: no second email
    assert c1.affected_trips[0].impact == "already_in_recovery" and c1.notified_count == 0 and q("SELECT COUNT(*) n FROM recoveries")[0]["n"] == 1


def test_delay_on_cancelled_flight_is_rejected(env):
    cancel(20)
    with pytest.raises(workflow.WorkflowError):
        delay(20, 30)


# ---- stale proposals / approvals on non-booked trips
def test_cancellation_invalidates_stale_proposals_and_pending_approvals(env):
    env.queue += [interp("new_trip", {"origin": "BOS", "destination": "ORD", "departure_date": "2026-12-10"}, authorizes=True)]
    r = send("book it", employee_id=4, subject="Urgent")  # pending approval on flight 18
    out = cancel(18)
    assert out.approvals_invalidated == 1 and out.affected_count == 0
    ap = q("SELECT status, invalidated_reason FROM approvals WHERE id = ?", r.approval_id)[0]
    assert ap == {"status": "invalidated", "invalidated_reason": "flight_disrupted"}
    assert workflow.handle_manager_email(sender="maria.chen@acme-corp.example", body=f"APPROVE {r.approval_id}").reason == "not_pending"
    p = cancel(2)  # seeded proposal for trip 2 lists flight 2 -> now stale; selecting from it is refused
    assert p.proposals_invalidated == 1 and q("SELECT invalidated_reason r FROM proposals WHERE trip_id = 2")[0]["r"] == "flight_disrupted"
    env.queue += [interp("select_flight", selected=4, authorizes=True)]
    assert send("Option 1", thread_id=2).action == "clarify_selection" and statuses(2) == []


def test_cancelling_the_trip_after_disruption_closes_recovery_without_restoring_seat(env):
    cancel(20)
    seats = flight(20)["available_seats"]
    env.queue += [interp("cancel_trip", authorizes_cancellation=True)]
    assert send("Please cancel the trip.", thread_id=3).action == "cancellation_confirmed"
    assert statuses(3) == [(20, "cancelled")] and flight(20)["available_seats"] == seats
    assert q("SELECT status, resolution FROM recoveries")[0] == {"status": "closed", "resolution": "trip_cancelled"}


def test_follow_up_request_for_earlier_arrival_keeps_disruption_context(env):
    cancel(20)
    env.queue += [interp("modify_trip", {"arrival_before": "2026-12-23T08:00"})]
    assert send("Can you find something that arrives earlier?", thread_id=3).action == "propose_options"
    ctx = last_ctx(env)
    assert ctx["disruption"]["involuntary_replacement"] and [o["flight_id"] for o in ctx["options"]] == [19]  # BA 112 arrives 07:00 GMT


def test_llm_failure_during_notification_is_retryable_and_state_stands(env, monkeypatch):
    real = env.compose_email
    monkeypatch.setattr(llm, "compose_email", lambda ctx: (_ for _ in ()).throw(llm.LLMError("down")))
    r = cancel(20)
    assert (r.notified_count, r.failed_notifications) == (0, 1) and flight(20)["status"] == "cancelled"
    assert q("SELECT COUNT(*) n FROM recoveries WHERE status = 'open'")[0]["n"] == 1
    monkeypatch.setattr(llm, "compose_email", real)
    cid = q("SELECT id FROM communications WHERE status = 'failed'")[0]["id"]
    workflow.retry_communication(cid)
    assert q("SELECT COUNT(*) n FROM messages WHERE thread_id = 3 AND direction = 'outbound'")[0]["n"] == 3  # 2 seeded + proactive email
    assert cancel(20, event_id="evt-cancel-20").duplicate


def test_api_flight_operations_and_events(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "api.db"))
    fake = FakeLLM()
    monkeypatch.setattr(llm, "interpret_email", fake.interpret_email)
    monkeypatch.setattr(llm, "compose_email", fake.compose_email)
    monkeypatch.setattr(llm, "ensure_configured", lambda: None)
    from backend.main import app
    with TestClient(app) as c:
        ops = {f["id"]: f for f in c.get("/api/flight-operations").json()}
        assert ops[20]["active_reservations"] == 1 and ops[22]["active_reservations"] == 0
        ev = {"event_id": "ui-1", "flight_id": 20, "type": "cancellation"}
        r = c.post("/api/flight-events", json=ev).json()
        assert (r["affected_count"], r["notified_count"], r["duplicate"]) == (1, 1, False)
        assert c.post("/api/flight-events", json=ev).json()["duplicate"] is True
        threads = {t["id"]: t for t in c.get("/api/threads").json()}
        assert threads[3]["disrupted"] is True and threads[2]["disrupted"] is False
        trip = c.get("/api/trips/3").json()
        assert trip["booking"]["flight"]["status"] == "cancelled" and trip["recoveries"][0]["status"] == "open" and trip["recoveries"][0]["event_type"] == "cancellation"
        assert c.get("/api/trips/3/options").json()["mode"] == "disruption_replacement"
        assert c.post("/api/flight-events", json={"event_id": "x", "flight_id": 20, "type": "delay"}).status_code == 422
        assert c.post("/api/flight-events", json={"event_id": "y", "flight_id": 999, "type": "cancellation"}).status_code == 404
