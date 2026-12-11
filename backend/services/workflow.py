"""Email workflow orchestrator. Independent of HTTP and the frontend; a Gmail adapter can call handle_incoming_email().

Phases (state is committed before any outgoing-email LLM call, so an LLM failure can never cause a re-booking):
  A  persist the inbound email                    (tx, idempotent on external_id)
  B  interpret it with the LLM                    (no DB writes)
  C  apply updates, evaluate, decide, execute     (one atomic tx: constraints, proposal / approval / booking / change /
                                                   cancellation, events, and the outgoing emails queued in `communications`
                                                   together with the verified facts they must be composed from)
  D  deliver queued emails: LLM composes, message / outbox row is persisted (a failure is recorded and can be retried
                                                   with retry_communication() without repeating any action)
Manager replies ("APPROVE 4" / "REJECT 4") go through handle_manager_email(), which is deterministic end to end.
"""
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from pydantic import BaseModel

from ..database import execute, fetch_all, fetch_one, get_db, record_event
from ..models import FlightEvaluation
from ..seed import demo_now
from . import approvals as approval_service
from . import booking as booking_service
from . import llm, queries
from .airports import airport_tz, fmt_local, hm, load_airports, parse_dt, usd
from .flight_search import flight_violations, missing_fields, trip_constraints
from .options import evaluate_trip_options

AGENT_EMAIL = "travel@acme-corp.example"
_START = time.monotonic()
TRIP_FIELDS = ("origin", "destination", "departure_date", "arrival_before", "cabin_preference")


class WorkflowError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class WorkflowResult(BaseModel):
    thread_id: int
    trip_id: int
    inbound_message_id: int
    outbound_message_id: int | None = None
    action: str
    duplicate: bool = False
    booking_id: int | None = None
    approval_id: int | None = None
    outbox_ids: list[int] = []


class ManagerResult(BaseModel):
    action: str                      # approval_approved | approval_rejected | approval_invalidated | approval_needs_reconfirmation | manager_command_refused
    approval_id: int | None = None
    trip_id: int | None = None
    booking_id: int | None = None
    message: str | None = None       # human-readable reason when the command was refused / invalidated
    reason: str | None = None


class CommunicationResult(BaseModel):
    communication_id: int
    status: str


def clock() -> datetime:
    """Demo clock that advances with real time, so messages sent during a session stay ordered."""
    return demo_now() + timedelta(seconds=time.monotonic() - _START)


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ views handed to the LLM (facts only)

def flight_view(f: dict) -> dict:
    return {"flight_id": f["id"], "airline": f["airline"], "flight_number": f["flight_number"],
            "route": f"{f['origin']} -> {f['destination']}", "departs": fmt_local(parse_dt(f["departure_time"])),
            "arrives": fmt_local(parse_dt(f["arrival_time"])), "duration": hm(f["duration_minutes"]),
            "cabin": f["cabin"], "price_usd": usd(round(f["price"] * 100)), "operational_status": f.get("status", "scheduled")}


def usd_signed(cents: int) -> str:
    return f"{'+' if cents >= 0 else '-'}{usd(abs(cents))}"


def option_view(ev: FlightEvaluation, n: int | None) -> dict:
    v = flight_view(ev.flight.model_dump()) | {"option_number": n, "classification": ev.classification}
    if ev.rebooking_increase_cents is not None:  # alternative to an existing reservation
        v["incremental_cost_vs_current_reservation"] = usd_signed(ev.rebooking_increase_cents)
    v["requires_manager_approval"] = ev.requires_manager_approval
    v["policy_exceptions"] = [r.explanation for r in ev.policy_results if r.result == "failed"]
    return v


def trip_state(trip: dict) -> dict:
    prefs = trip.get("preferences") or {}
    return {"trip_id": trip["id"], "revision": trip["revision"], "status": trip["status"],
            **{k: trip.get(k) for k in TRIP_FIELDS}, "hard_requirements": prefs.get("hard", {}), "soft_preferences": prefs.get("soft", {})}


def _history(conn, thread_id: int, exclude_id: int | None = None, limit: int = 8) -> list[dict]:
    rows = fetch_all(conn, "SELECT id, direction, created_at, body FROM messages WHERE thread_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                     (thread_id, limit + 1))
    rows = [r for r in rows if r["id"] != exclude_id][:limit]
    return [{"from": "employee" if r["direction"] == "inbound" else "travel_desk", "sent_at": r["created_at"], "body": r["body"][:800]}
            for r in reversed(rows)]


def latest_proposal(conn, trip_id: int) -> dict | None:
    row = fetch_one(conn, "SELECT * FROM proposals WHERE trip_id = ? AND invalidated_reason IS NULL ORDER BY id DESC LIMIT 1", (trip_id,))
    if row:
        row["flight_ids"] = json.loads(row.pop("flight_ids_json"))
    return row


def _proposal_views(conn, prop: dict | None) -> list[dict]:
    if not prop:
        return []
    out = []
    for n, fid in enumerate(prop["flight_ids"], 1):
        f = queries.get_flight(conn, fid)
        if f:
            out.append(flight_view(f) | {"option_number": n, "proposal_trip_revision": prop["trip_revision"]})
    return out


# ------------------------------------------------------------------ applying interpreted updates

def _snapshot(trip: dict, prefs: dict) -> dict:
    flat = {k: trip.get(k) for k in TRIP_FIELDS}
    for group in ("hard", "soft"):
        for k, v in (prefs.get(group) or {}).items():
            flat[f"{group}.{k}"] = v
    return flat


def apply_interpretation(conn, trip_id: int, interp: llm.EmailInterpretation, now: datetime) -> tuple[dict, list[str], bool]:
    """Merge only the changed fields into the trip. Returns (changes, issues, revision_changed)."""
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    prefs = json.loads(trip["preferences_json"] or "{}")
    before = _snapshot(trip, prefs)
    airports, issues = load_airports(), []

    u = interp.constraint_updates
    for f in ("origin", "destination"):
        v = (getattr(u, f) or "").strip().upper()
        if v:
            if v in airports:
                trip[f] = v
            else:
                issues.append(f"unsupported_airport:{v} (supported: {', '.join(airports)})")
    if u.departure_date:
        if interp.date_certainty != "specific":  # never accept a guessed date
            issues.append("vague_departure_date: the employee has not given a specific departure date")
        else:
            try:
                trip["departure_date"] = date.fromisoformat(u.departure_date).isoformat()
            except ValueError:
                issues.append(f"invalid_departure_date:{u.departure_date}")
    if u.arrival_before:
        try:
            datetime.fromisoformat(u.arrival_before)
            trip["arrival_before"] = u.arrival_before
        except ValueError:
            issues.append(f"invalid_arrival_deadline:{u.arrival_before}")
    if u.cabin_preference:
        trip["cabin_preference"] = u.cabin_preference

    for group, model in (("hard", interp.hard_requirements), ("soft", interp.soft_preferences)):
        bucket = prefs.setdefault(group, {})
        for k, v in model.model_dump().items():
            if v in (None, []):
                continue
            if k == "preferred_departure_window" and len(v) != 2:
                issues.append("invalid_preferred_departure_window")
                continue
            bucket[k] = v

    for name in interp.removed_constraints:
        name = name.strip()
        if name in TRIP_FIELDS:
            trip[name] = None
        else:
            group, _, key = name.partition(".")
            if key and group in ("hard", "soft"):
                prefs.get(group, {}).pop(key, None)
            else:  # bare key such as "latest_departure"
                for g in ("hard", "soft"):
                    prefs.get(g, {}).pop(name, None)
    for g in ("hard", "soft"):
        if not prefs.get(g):
            prefs.pop(g, None)

    # Offset-less deadlines are destination-local: store the destination's UTC offset so the value is unambiguous.
    ab = trip.get("arrival_before")
    if ab and trip.get("destination") in airports:
        dt = datetime.fromisoformat(ab)
        if dt.tzinfo is None:
            trip["arrival_before"] = dt.replace(tzinfo=airport_tz(trip["destination"]), second=0).isoformat()

    after = _snapshot(trip, prefs)
    before = {k: v for k, v in before.items() if v is not None}
    after_nn = {k: v for k, v in after.items() if v is not None}
    changes = {k: [before.get(k), after_nn.get(k)] for k in set(before) | set(after_nn) if before.get(k) != after_nn.get(k)}
    # Soft preferences (and cabin preference) only re-rank flights; they never change which flights are viable or policy
    # outcomes, so they do not start a new revision. Everything else is material: new revision, stale proposals, voided approvals.
    material = any(not (k.startswith("soft.") or k == "cabin_preference") for k in changes)
    if changes:
        status = "draft" if material and trip["status"] in ("options_proposed", "awaiting_approval") else trip["status"]
        conn.execute(
            "UPDATE trips SET origin=?, destination=?, departure_date=?, arrival_before=?, cabin_preference=?, preferences_json=?, "
            "status=?, revision=revision+?, updated_at=? WHERE id=?",
            (trip["origin"], trip["destination"], trip["departure_date"], trip["arrival_before"], trip["cabin_preference"],
             json.dumps(prefs, sort_keys=True), status, 1 if material else 0, _iso(now), trip_id))
        if material:
            booking_service.invalidate_pending_approvals(conn, trip_id, "trip_revision_changed", now)
    return changes, issues, material


# ------------------------------------------------------------------ decision + execution (phase C)

@dataclass
class Decision:
    action: str
    extras: dict = field(default_factory=dict)
    booking_id: int | None = None
    approval_id: int | None = None
    manager: dict | None = None            # set when a manager approval request email must be queued
    manager_extras: dict = field(default_factory=dict)


def _reservation_view(conn, trip_id: int) -> dict | None:
    b = fetch_one(conn, "SELECT * FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip_id,))
    if not b:
        return None
    f = queries.get_flight(conn, b["flight_id"])
    usable = f["status"] != "cancelled"
    return {"booking_id": b["id"], "status": "confirmed" if usable else "flight_cancelled_reservation_not_usable", "usable": usable,
            "paid_usd": usd(round(b["booked_price"] * 100)), "flight": flight_view(f)}


def _open_recovery(conn, trip_id: int) -> dict | None:
    return fetch_one(conn, "SELECT * FROM recoveries WHERE trip_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1", (trip_id,))


def disruption_info(conn, rec: dict) -> dict:
    """Verified facts about a disruption recovery case, for emails and for the interpreter."""
    d = fetch_one(conn, "SELECT * FROM disruptions WHERE id = ?", (rec["disruption_id"],))
    before, after = json.loads(d["before_json"]), json.loads(d["after_json"])
    f = queries.get_flight(conn, rec["flight_id"])
    info = {"recovery_id": rec["id"], "recovery_status": rec["status"], "resolution": rec["resolution"], "event_type": d["type"],
            "impact_on_traveler": rec["impact"], "original_flight": flight_view(f), "flight_operational_status": f["status"],
            "original_flight_usable": f["status"] != "cancelled",
            "previous_departure": fmt_local(parse_dt(before["departure_time"])), "previous_arrival": fmt_local(parse_dt(before["arrival_time"])),
            "involuntary_replacement": True,
            "advance_booking_rule": "waived for this involuntary replacement; all other policies still apply"}
    if d["type"] == "delay":
        info |= {"delay_minutes": d["delay_minutes"], "new_departure": fmt_local(parse_dt(after["departure_time"])),
                 "new_arrival": fmt_local(parse_dt(after["arrival_time"]))}
    return info


def _propose(conn, trip: dict, evs: list[FlightEvaluation], now: datetime) -> list[dict]:
    execute(conn, "INSERT INTO proposals (trip_id, trip_revision, flight_ids_json, created_at) VALUES (?, ?, ?, ?)",
            (trip["id"], trip["revision"], json.dumps([e.flight.id for e in evs]), _iso(now)))
    conn.execute("UPDATE trips SET status = 'options_proposed', updated_at = ? WHERE id = ? AND status IN ('draft','options_proposed')",
                 (_iso(now), trip["id"]))
    views = [option_view(e, n) for n, e in enumerate(evs, 1)]
    record_event(conn, "proposal.created", {"trip_id": trip["id"], "trip_revision": trip["revision"],
                                            "flight_ids": [e.flight.id for e in evs]}, _iso(now))
    return views


def _find(result, flight_id: int) -> FlightEvaluation | None:
    return next((e for e in result.compliant_options + result.approval_options + result.ineligible_options if e.flight.id == flight_id), None)


def _confirmed(conn, res, current, approved_by: str | None = None) -> Decision:
    """Verified facts for a successful new booking or replacement."""
    booking = {"confirmed": True, "booking_id": res.booking_id, "simulated": True, "flight": option_view(res.evaluation, None)}
    extras: dict = {"booking": booking}
    if approved_by:
        extras["approved_by_manager"] = approved_by
    if res.original_booking_id:
        orig = queries.get_flight(conn, res.original_flight_id)
        extras["is_replacement"] = True
        if res.details.get("recovery_id"):
            rec = fetch_one(conn, "SELECT * FROM recoveries WHERE id = ?", (res.details["recovery_id"],))
            extras["disruption"] = disruption_info(conn, rec)
        extras["replacement"] = {"original_flight": flight_view(orig), "original_fare": usd(res.original_price_cents),
                                 "new_fare": usd(res.price_cents), "incremental_cost": usd_signed(res.incremental_cost_cents),
                                 "original_reservation_status": "replaced (no longer active)"}
        return Decision("replacement_confirmed", extras, booking_id=res.booking_id)
    return Decision("booking_confirmed", extras, booking_id=res.booking_id)


def _failed(conn, trip, res, now, current) -> Decision:
    fresh = evaluate_trip_options(conn, trip["id"], now=now)
    pool = fresh.compliant_options or fresh.approval_options
    views = _propose(conn, trip, pool[:3], now) if pool else []
    return Decision("booking_failed", {"booking": {"confirmed": False, "failure_reason": res.reason, "failure_detail": res.message},
                                       "options": views, "outcome": fresh.outcome, "is_replacement": bool(current),
                                       "original_reservation_intact": bool(current)})


def _execute(conn, trip, ev, current, now, approval_id=None, approved_by=None) -> Decision:
    if current:
        res = booking_service.replace_booking(conn, trip["id"], ev.flight.id, now, expected_booking_id=current["id"], approval_id=approval_id)
    else:
        res = booking_service.book_flight(conn, trip["id"], ev.flight.id, now, approval_id=approval_id)
    return _confirmed(conn, res, current, approved_by) if res.success else _failed(conn, trip, res, now, current)


def _approval_view(conn, approval_id: int, ev: FlightEvaluation, manager: dict, status: str, current) -> dict:
    v = {"approval_id": approval_id, "status": status, "manager": manager["name"], "flight": option_view(ev, None),
         "fare": usd(ev.price_cents), "exceptions": [r.explanation for r in ev.policy_results if r.result == "failed"],
         "kind": "replacement" if current else "new_booking"}
    if current:
        orig = queries.get_flight(conn, current["flight_id"])
        v["original_flight"], v["original_fare"] = flight_view(orig), usd(round(current["booked_price"] * 100))
        v["incremental_cost"] = usd_signed(ev.price_cents - round(current["booked_price"] * 100))
    return v


def _request_approval(conn, trip, emp, ev, current, inbound_id, interp, now) -> Decision:
    manager = queries.get_employee(conn, emp["manager_id"])
    if not manager:
        return Decision("approval_unavailable", {"notes": ["The employee has no manager on file, so approval cannot be requested."]})
    row = fetch_one(conn, "SELECT * FROM approvals WHERE trip_id = ? AND trip_revision = ? AND flight_id = ? AND approver_id = ? ORDER BY id DESC LIMIT 1",
                    (trip["id"], trip["revision"], ev.flight.id, manager["id"]))
    extras_base = {"is_replacement": bool(current), "original_reservation_remains_active": bool(current)}
    if row and row["status"] == "pending":
        return Decision("approval_already_pending", extras_base | {"approval": _approval_view(conn, row["id"], ev, manager, "pending", current)},
                        approval_id=row["id"])
    if row and row["status"] == "rejected":
        return Decision("approval_already_decided", extras_base | {"approval": _approval_view(conn, row["id"], ev, manager, "rejected", current)})
    if row and row["status"] == "approved" and row["executed_booking_id"] is None:
        return _execute(conn, trip, ev, current, now, approval_id=row["id"], approved_by=manager["name"])
    authorization = {"employee_id": emp["id"], "employee_email": emp["email"], "message_id": inbound_id, "authorized_at": _iso(now),
                     "kind": "replacement" if current else "new_booking", "flight_id": ev.flight.id, "trip_revision": trip["revision"],
                     "instruction": interp.summary}
    approval_id = approval_service.create_approval(conn, trip, manager, ev, "replacement" if current else "new_booking",
                                                   current["id"] if current else None, authorization, now)
    if not current:
        conn.execute("UPDATE trips SET status = 'awaiting_approval', updated_at = ? WHERE id = ?", (_iso(now), trip["id"]))
    approval = _approval_view(conn, approval_id, ev, manager, "pending", current)
    return Decision("approval_requested", extras_base | {"approval": approval}, approval_id=approval_id, manager=manager,
                    manager_extras={"employee_name": emp["name"], "approval": approval, "trip_summary": trip_state(trip), **extras_base})


def _cancel(conn, trip, now, base) -> Decision:
    res = booking_service.cancel_trip(conn, trip["id"], now)
    if not res.success:
        return Decision("cancellation_failed", base | {"cancellation": {"confirmed": False, "detail": res.message}})
    cancelled_flight = queries.get_flight(conn, res.flight_id) if res.flight_id else None
    return Decision("cancellation_confirmed", base | {"cancellation": {
        "confirmed": True, "already_cancelled": res.already_cancelled, "had_reservation": res.cancelled_booking_id is not None,
        "cancelled_flight": flight_view(cancelled_flight) if cancelled_flight else None,
        "refund": usd(res.refund_cents) if res.cancelled_booking_id else None,
        "refund_note": "Simulated provider: full refund, no cancellation fee." if res.cancelled_booking_id else None,
        "pending_approvals_voided": res.invalidated_approval_ids}})


def decide_and_execute(conn, thread: dict, emp: dict, interp: llm.EmailInterpretation, inbound_id: int | None, now: datetime) -> Decision:
    trip_id = thread["trip_id"]
    trip = queries.get_trip(conn, trip_id)
    base = {"requested_intent": interp.intent, "request_summary": interp.summary}

    # --- cancellation (only on explicit authorization; idempotent)
    if interp.authorizes_cancellation:
        return _cancel(conn, trip, now, base)
    if trip["status"] == "cancelled":
        return Decision("trip_already_cancelled", base)
    if interp.intent == "cancel_trip":
        return Decision("cancellation_confirmation_needed", base | {"is_replacement": bool(trip["booking"])})

    changes, issues, rev_changed = apply_interpretation(conn, trip_id, interp, now)
    record_event(conn, "agent.interpreted", {"trip_id": trip_id, "thread_id": thread["id"], "intent": interp.intent,
                                             "authorizes_booking": interp.authorizes_booking, "authorizes_cancellation": interp.authorizes_cancellation,
                                             "selected_flight_id": interp.selected_flight_id, "summary": interp.summary, "changes": changes,
                                             "issues": issues, "trip_revision": trip["revision"] + (1 if rev_changed else 0)}, _iso(now))
    trip = queries.get_trip(conn, trip_id)
    current = trip["booking"]
    base |= {"changes": changes, "is_replacement": bool(current)}
    if issues:
        return Decision("clarify_request", base | {"issues": issues, "missing_fields": missing_fields(trip_constraints(trip)), "trip": trip_state(trip)})
    if interp.intent == "unclear" and not changes and not interp.selected_flight_id:
        return Decision("clarify_request", base | {"issues": ["The request was unclear."], "trip": trip_state(trip)})
    rec = _open_recovery(conn, trip_id)
    if rec and rec["impact"] == "delay_violates_constraints":
        flight_now = queries.get_flight(conn, rec["flight_id"])
        still_violates = flight_violations(flight_now, trip_constraints(trip), now)
        if interp.accepts_disrupted_flight or (rev_changed and not still_violates and not (interp.authorizes_booking or interp.selected_flight_id)):
            resolution = "kept_delayed_flight" if interp.accepts_disrupted_flight else "constraints_adjusted"
            conn.execute("UPDATE recoveries SET status = 'resolved', resolution = ?, closed_at = ? WHERE id = ?", (resolution, _iso(now), rec["id"]))
            record_event(conn, "disruption.resolved", {"trip_id": trip_id, "recovery_id": rec["id"], "resolution": resolution}, _iso(now))
            return Decision("disruption_resolved_keep_flight", base | {"disruption": disruption_info(conn, fetch_one(conn, "SELECT * FROM recoveries WHERE id = ?", (rec["id"],)))})
    if current and not rec and not (changes or interp.selected_flight_id or interp.authorizes_booking
                                    or interp.intent in ("modify_trip", "select_flight", "confirm_booking", "new_trip")):
        return Decision("booked_trip_status", base)

    result = evaluate_trip_options(conn, trip_id, now=now)  # includes the existing reservation (fare + incremental cost) automatically
    common = base | {"outcome": result.outcome, "reference_fare": result.reference_fare.explanation if result.reference_fare else None}
    prop = latest_proposal(conn, trip_id)
    valid_prop = prop if prop and prop["trip_revision"] == trip["revision"] else None

    # --- which proposed flight (if any) does the employee mean? Always resolved against the stored proposal.
    selected, problem = None, None
    if interp.selected_flight_id is not None:
        if rev_changed:
            problem = "selection_ignored_constraints_changed"
        elif valid_prop and interp.selected_flight_id in valid_prop["flight_ids"]:
            selected = interp.selected_flight_id
        else:
            problem = "selected_flight_not_in_proposal"
    elif interp.authorizes_booking and valid_prop and len(valid_prop["flight_ids"]) == 1:
        selected = valid_prop["flight_ids"][0]

    if problem:
        pool = result.compliant_options or result.approval_options
        return Decision("clarify_selection", common | {"options": _propose(conn, trip, pool[:3], now) if pool else [], "notes": [problem],
                                                         "required_next_action": "Nothing has been booked or changed. Explain briefly why the selection could not be used (if the constraints changed or the option is no longer valid, say the options were refreshed), list the options, and ask the employee to reply with the option number and an explicit instruction to book it."})
    if selected is not None and current and selected == current["flight_id"]:
        return Decision("booked_trip_status", base | {"notes": ["The selected flight is the one already booked."]})
    if selected is None and interp.intent in ("select_flight", "confirm_booking") and valid_prop and len(valid_prop["flight_ids"]) > 1 \
            and not interp.authorizes_booking:
        return Decision("clarify_selection", common | {"options": _proposal_views(conn, valid_prop), "notes": ["which_option_unclear"],
                                                         "required_next_action": "Nothing has been booked. Ask which option number the employee wants and to confirm explicitly that they want it booked."})

    if selected is not None:
        ev = _find(result, selected)
        number = valid_prop["flight_ids"].index(selected) + 1
        if not interp.authorizes_booking:  # mentioning / asking about an option never books
            return Decision("option_details", common | {"options": [option_view(ev, number)] if ev and ev.classification != "ineligible" else [],
                                                        "notes": ["Nothing was booked or changed; booking needs an explicit instruction."]})
        if ev is None or ev.classification == "ineligible":
            return _failed(conn, trip, booking_service.BookingResult(False, "not_bookable", "The selected flight can no longer be booked for the current trip constraints."), now, current)
        if ev.classification == "requires_approval":
            return _request_approval(conn, trip, emp, ev, current, inbound_id, interp, now)
        return _execute(conn, trip, ev, current, now)

    if result.outcome == "missing_information":
        return Decision("ask_missing_information", common | {"missing_fields": result.missing_fields, "trip": trip_state(trip)})
    if result.outcome == "no_viable_flights":
        return Decision("explain_no_viable_flights", common | {
            "reasons": [r.message for r in result.reasons + result.filtering_reasons], "trip": trip_state(trip),
            "original_reservation_intact": bool(current)})
    # Executing a change to an existing reservation needs the employee to have said so *and* either named a flight or changed constraints.
    may_execute = interp.authorizes_booking and (not current or bool(changes))
    if result.outcome == "compliant_options_available":
        if may_execute:
            return _execute(conn, trip, result.compliant_options[0], current, now)
        return Decision("propose_options", common | {"options": _propose(conn, trip, result.compliant_options[:3], now)})
    best = result.approval_options[0]
    if may_execute:
        return _request_approval(conn, trip, emp, best, current, inbound_id, interp, now)
    return Decision("propose_exception", common | {
        "options": _propose(conn, trip, result.approval_options[:3], now),
        "why_no_compliant_option": [r.message for r in result.reasons], "best_exception_option_number": 1})


# ------------------------------------------------------------------ communications (queue -> compose -> deliver)

def _context(conn, action: str, thread: dict, recipient: dict, role: str, trip_id: int, extras: dict, now: datetime, required=()) -> dict:
    ctx = {"action": action, "recipient": {"name": recipient["name"], "email": recipient["email"], "role": role},
           "thread_subject": thread["subject"], "current_time": _iso(now),
           "trip": trip_state(queries.get_trip(conn, trip_id)), **extras, "required_text": list(required)}
    rec = _open_recovery(conn, trip_id)
    if rec and "disruption" not in extras:
        ctx["disruption"] = disruption_info(conn, rec)
    if role == "employee":
        ctx["current_reservation"] = _reservation_view(conn, trip_id)
        ctx["conversation_tail"] = _history(conn, thread["id"], limit=6)
    return ctx


def _queue(conn, kind: str, recipient: dict, thread: dict, trip_id: int, approval_id: int | None, ctx: dict, now: datetime) -> int:
    return execute(conn, "INSERT INTO communications (kind, trip_id, thread_id, approval_id, recipient, status, context_json, created_at) "
                         "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                   (kind, trip_id, thread["id"], approval_id, recipient["email"], json.dumps(ctx), _iso(now)))


def _queue_decision_emails(conn, decision: Decision, thread: dict, emp: dict, trip_id: int, now: datetime) -> tuple[int | None, int | None]:
    """Queue the employee reply (and the manager request, if an approval was created). Returns (employee_comm, manager_comm)."""
    mgr_comm = None
    if decision.manager:
        commands = [f"To approve, reply with exactly: APPROVE {decision.approval_id}", f"To reject, reply with exactly: REJECT {decision.approval_id}"]
        mctx = _context(conn, "manager_approval_request", thread, decision.manager, "manager", trip_id, decision.manager_extras, now, commands)
        mgr_comm = _queue(conn, "manager_approval_request", decision.manager, thread, trip_id, decision.approval_id, mctx, now)
    ectx = _context(conn, decision.action, thread, emp, "employee", trip_id, decision.extras, now)
    return _queue(conn, "employee_reply", emp, thread, trip_id, decision.approval_id, ectx, now), mgr_comm


def _enforce(email: llm.ComposedEmail, required: list[str]) -> llm.ComposedEmail:
    missing = [t for t in required if t not in email.body]
    return email.model_copy(update={"body": email.body.rstrip() + "\n\n" + "\n".join(missing)}) if missing else email


def _log_error(thread_id, trip_id, phase, err, committed, now, **extra):
    with get_db() as conn:
        record_event(conn, "agent.error", {"thread_id": thread_id, "trip_id": trip_id, "phase": phase, "error": str(err),
                                           "state_committed": committed, **extra}, _iso(now))


def _deliver(comm_id: int, now: datetime, override: dict | None = None) -> None:
    """Compose one queued email with the LLM and persist it. On failure the communication is marked failed and the error re-raised."""
    with get_db(immediate=True) as conn:
        comm = fetch_one(conn, "SELECT * FROM communications WHERE id = ?", (comm_id,))
        if comm["status"] == "sent":
            return
        ctx = json.loads(comm["context_json"])
        if override:
            ctx |= override
            conn.execute("UPDATE communications SET context_json = ? WHERE id = ?", (json.dumps(ctx), comm_id))
    try:
        email = _enforce(llm.compose_email(ctx), ctx.get("required_text", []))
    except (llm.LLMError, llm.LLMConfigError) as e:
        with get_db(immediate=True) as conn:
            conn.execute("UPDATE communications SET status = 'failed', error = ? WHERE id = ?", (str(e), comm_id))
            if comm["kind"] == "manager_approval_request" and comm["approval_id"]:
                conn.execute("UPDATE approvals SET manager_email_status = 'failed' WHERE id = ?", (comm["approval_id"],))
        _log_error(comm["thread_id"], comm["trip_id"], "compose", e, True, now, communication_id=comm_id, kind=comm["kind"])
        raise
    sent_at = _iso(now + timedelta(seconds=1))
    with get_db(immediate=True) as conn:
        if comm["kind"] == "employee_reply":
            mid = execute(conn, "INSERT INTO messages (thread_id, sender, recipient, body, direction, created_at, subject) VALUES (?, ?, ?, ?, 'outbound', ?, ?)",
                          (comm["thread_id"], AGENT_EMAIL, comm["recipient"], email.body.strip(), sent_at, email.subject.strip()))
            conn.execute("UPDATE communications SET status = 'sent', message_id = ?, sent_at = ?, error = NULL WHERE id = ?", (mid, sent_at, comm_id))
            record_event(conn, "email.sent", {"message_id": mid, "thread_id": comm["thread_id"], "trip_id": comm["trip_id"], "action": ctx["action"],
                                              "subject": email.subject, "communication_id": comm_id}, sent_at)
        else:
            oid = execute(conn, "INSERT INTO outbox (kind, trip_id, thread_id, approval_id, recipient, subject, body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                          (comm["kind"], comm["trip_id"], comm["thread_id"], comm["approval_id"], comm["recipient"], email.subject.strip(), email.body.strip(), sent_at))
            conn.execute("UPDATE communications SET status = 'sent', outbox_id = ?, sent_at = ?, error = NULL WHERE id = ?", (oid, sent_at, comm_id))
            conn.execute("UPDATE approvals SET manager_email_status = 'queued' WHERE id = ?", (comm["approval_id"],))
            record_event(conn, "outbox.queued", {"outbox_id": oid, "trip_id": comm["trip_id"], "approval_id": comm["approval_id"], "recipient": comm["recipient"],
                                                 "subject": email.subject, "body": email.body, "communication_id": comm_id}, sent_at)


def _deliver_decision_emails(employee_comm: int, manager_comm: int | None, now: datetime) -> None:
    """Manager request first: if it cannot be composed the employee must not be told the manager was notified."""
    manager_failed = False
    if manager_comm:
        try:
            _deliver(manager_comm, now)
        except (llm.LLMError, llm.LLMConfigError):
            manager_failed = True
    override = None
    if manager_comm:
        override = {"action": "approval_recorded_manager_not_yet_notified", "manager_notified": False} if manager_failed else {"manager_notified": True}
    _deliver(employee_comm, now, override)


def retry_communication(comm_id: int, now: datetime | None = None) -> CommunicationResult:
    """Re-compose and deliver a failed email from its stored verified context. Performs no booking or approval work."""
    llm.ensure_configured()
    now = now or clock()
    with get_db() as conn:
        comm = fetch_one(conn, "SELECT id, status FROM communications WHERE id = ?", (comm_id,))
    if not comm:
        raise WorkflowError(f"Communication {comm_id} not found.", 404)
    if comm["status"] == "sent":
        return CommunicationResult(communication_id=comm_id, status="sent")
    _deliver(comm_id, now)
    return CommunicationResult(communication_id=comm_id, status="sent")


# ------------------------------------------------------------------ orchestrators

def handle_incoming_email(*, body: str, thread_id: int | None = None, employee_id: int | None = None, subject: str | None = None,
                          external_id: str | None = None, now: datetime | None = None) -> WorkflowResult:
    """Process one inbound employee email end to end. Pass thread_id for a reply, or employee_id+subject to open a new thread and trip."""
    if not body or not body.strip():
        raise WorkflowError("Email body is empty.")
    llm.ensure_configured()  # fail before persisting anything if the LLM is unavailable
    now = now or clock()

    # A: persist inbound (idempotent on external_id; a duplicate whose decision was never recorded resumes at B)
    with get_db(immediate=True) as conn:
        dup = fetch_one(conn, "SELECT * FROM messages WHERE external_id = ?", (external_id,)) if external_id else None
        if dup:
            decided = fetch_one(conn, "SELECT id FROM events WHERE event_type = 'agent.decision' "
                                      "AND json_extract(payload_json, '$.inbound_message_id') = ?", (dup["id"],))
            t = fetch_one(conn, "SELECT * FROM threads WHERE id = ?", (dup["thread_id"],))
            if decided:
                return WorkflowResult(thread_id=dup["thread_id"], trip_id=t["trip_id"], inbound_message_id=dup["id"],
                                      action="duplicate_ignored", duplicate=True)
            # Earlier attempt stored the email but failed before deciding: nothing was executed, so resume from interpretation.
            thread, inbound_id, thread_id, trip_id, body = t, dup["id"], t["id"], t["trip_id"], dup["body"]
            emp = queries.get_employee(conn, t["employee_id"])
        else:
            if thread_id is None:
                if employee_id is None or not (subject or "").strip():
                    raise WorkflowError("employee_id and subject are required to start a new thread.")
                if not queries.get_employee(conn, employee_id):
                    raise WorkflowError(f"Employee {employee_id} not found.", 404)
                trip_id = execute(conn, "INSERT INTO trips (employee_id, status, revision, preferences_json, created_at, updated_at) "
                                        "VALUES (?, 'draft', 1, '{}', ?, ?)", (employee_id, _iso(now), _iso(now)))
                thread_id = execute(conn, "INSERT INTO threads (employee_id, trip_id, subject, created_at) VALUES (?, ?, ?, ?)",
                                    (employee_id, trip_id, subject.strip(), _iso(now)))
            thread = fetch_one(conn, "SELECT * FROM threads WHERE id = ?", (thread_id,))
            if not thread:
                raise WorkflowError(f"Thread {thread_id} not found.", 404)
            emp = queries.get_employee(conn, thread["employee_id"])
            trip_id = thread["trip_id"]
            inbound_id = execute(conn, "INSERT INTO messages (thread_id, sender, recipient, body, direction, created_at, external_id) "
                                       "VALUES (?, ?, ?, ?, 'inbound', ?, ?)", (thread_id, emp["email"], AGENT_EMAIL, body.strip(), _iso(now), external_id))
            record_event(conn, "email.received", {"message_id": inbound_id, "thread_id": thread_id, "trip_id": trip_id}, _iso(now))

    # B: interpret
    with get_db() as conn:
        trip = queries.get_trip(conn, trip_id)
        args = dict(email={"sender": emp["email"], "body": body.strip()}, trip_state=trip_state(trip),
                    history=_history(conn, thread_id, exclude_id=inbound_id), previous_proposal=_proposal_views(conn, latest_proposal(conn, trip_id)),
                    supported_airports={k: {"city": v["city"], "utc_offset": v["utc_offset"]} for k, v in load_airports().items()},
                    email_time=_iso(now), demo_clock=_iso(demo_now()), current_reservation=_reservation_view(conn, trip_id))
    try:
        interp = llm.interpret_email(**args)
    except (llm.LLMError, llm.LLMConfigError) as e:
        _log_error(thread_id, trip_id, "interpret", e, False, now)
        raise

    # C: decide, execute, and queue the emails (atomic)
    with get_db(immediate=True) as conn:
        decision = decide_and_execute(conn, thread, emp, interp, inbound_id, now)
        record_event(conn, "agent.decision", {"trip_id": trip_id, "thread_id": thread_id, "action": decision.action,
                                              "inbound_message_id": inbound_id, "outcome": decision.extras.get("outcome"), "booking_id": decision.booking_id,
                                              "approval_id": decision.approval_id,
                                              "option_flight_ids": [o["flight_id"] for o in decision.extras.get("options", [])]}, _iso(now))
        employee_comm, manager_comm = _queue_decision_emails(conn, decision, thread, emp, trip_id, now)

    # D: compose + deliver (state is already committed; a failure here never undoes or repeats it)
    _deliver_decision_emails(employee_comm, manager_comm, now)
    with get_db() as conn:
        out = fetch_one(conn, "SELECT message_id FROM communications WHERE id = ?", (employee_comm,))
        outbox = [r["outbox_id"] for r in fetch_all(conn, "SELECT outbox_id FROM communications WHERE id = ?", (manager_comm,)) if r["outbox_id"]] if manager_comm else []
    return WorkflowResult(thread_id=thread_id, trip_id=trip_id, inbound_message_id=inbound_id, outbound_message_id=out["message_id"],
                          action=decision.action, booking_id=decision.booking_id, approval_id=decision.approval_id, outbox_ids=outbox)


def handle_manager_email(*, sender: str, body: str, trip_id: int | None = None, now: datetime | None = None) -> ManagerResult:
    """Process a (simulated) email from a manager. Deterministic: parses APPROVE/REJECT <id>, validates, executes, then notifies the employee."""
    if not body or not body.strip():
        raise WorkflowError("Email body is empty.")
    llm.ensure_configured()
    now = now or clock()
    with get_db(immediate=True) as conn:
        out = approval_service.process_manager_decision(conn, sender, body, now, trip_id)
        if out.status == "refused":
            return ManagerResult(action="manager_command_refused", approval_id=out.approval["id"] if out.approval else None, trip_id=out.trip_id,
                                 message=out.message, reason=out.reason)
        ap = out.approval
        thread = fetch_one(conn, "SELECT * FROM threads WHERE trip_id = ?", (ap["trip_id"],))
        emp = queries.get_employee(conn, thread["employee_id"])
        manager = queries.get_employee(conn, ap["approver_id"])
        trip = queries.get_trip(conn, ap["trip_id"])
        current = trip["booking"] if ap["kind"] == "replacement" or out.status != "approved_executed" else None
        ev_flight = queries.get_flight(conn, ap["flight_id"])
        approval_info = {"approval_id": ap["id"], "status": ap["status"], "manager": manager["name"], "kind": ap["kind"],
                         "flight": flight_view(ev_flight), "fare": usd(ap["approved_price_cents"]) if ap["approved_price_cents"] is not None else None}
        if out.status == "approved_executed":
            decision = _confirmed(conn, out.booking, current, approved_by=manager["name"])
            action = "approval_approved"
        else:
            if ap["kind"] == "new_booking":
                conn.execute("UPDATE trips SET status = 'draft', updated_at = ? WHERE id = ? AND status = 'awaiting_approval'", (_iso(now), trip["id"]))
            fresh = evaluate_trip_options(conn, trip["id"], now=now)
            pool = fresh.compliant_options or fresh.approval_options
            views = _propose(conn, queries.get_trip(conn, trip["id"]), pool[:3], now) if pool and trip["status"] != "cancelled" else []
            extras = {"approval": approval_info, "options": views, "is_replacement": ap["kind"] == "replacement",
                      "original_reservation_intact": bool(current), "reason": out.reason, "reason_detail": out.message, **out.details}
            decision = Decision({"rejected": "approval_rejected", "invalidated": "approval_invalidated",
                                 "needs_employee_confirmation": "approval_needs_reconfirmation"}[out.status], extras)
            action = decision.action
        decision.extras["approval"] = decision.extras.get("approval", approval_info)
        record_event(conn, "agent.decision", {"trip_id": trip["id"], "thread_id": thread["id"], "action": decision.action, "approval_id": ap["id"],
                                              "booking_id": decision.booking_id, "reason": out.reason}, _iso(now))
        employee_comm, _ = _queue_decision_emails(conn, decision, thread, emp, trip["id"], now)
    _deliver(employee_comm, now)
    return ManagerResult(action=action, approval_id=ap["id"], trip_id=trip["id"], booking_id=decision.booking_id, message=out.message, reason=out.reason)
