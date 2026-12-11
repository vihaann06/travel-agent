"""Email workflow orchestrator. Independent of HTTP and the frontend; a Gmail adapter can call handle_incoming_email().

Phases (state is committed before any outgoing-email LLM call, so an LLM failure can never cause a re-booking):
  A  persist the inbound email                    (tx, idempotent on external_id)
  B  interpret it with the LLM                    (no DB writes)
  C  apply updates, evaluate, decide, execute     (one atomic tx: constraints, proposal / approval / booking, events)
  D  compose outgoing email(s) with the LLM       (read-only)
  E  persist outgoing message / outbox + events   (tx)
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
from . import booking as booking_service
from . import llm, queries
from .airports import airport_tz, fmt_local, hm, load_airports, parse_dt, usd
from .flight_search import trip_constraints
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
            "cabin": f["cabin"], "price_usd": usd(round(f["price"] * 100))}


def option_view(ev: FlightEvaluation, n: int) -> dict:
    v = flight_view(ev.flight.model_dump()) | {"option_number": n, "classification": ev.classification}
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
    row = fetch_one(conn, "SELECT * FROM proposals WHERE trip_id = ? ORDER BY id DESC LIMIT 1", (trip_id,))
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
    if changes:
        status = "draft" if trip["status"] in ("options_proposed", "awaiting_approval") else trip["status"]
        conn.execute(
            "UPDATE trips SET origin=?, destination=?, departure_date=?, arrival_before=?, cabin_preference=?, preferences_json=?, "
            "status=?, revision=revision+1, updated_at=? WHERE id=?",
            (trip["origin"], trip["destination"], trip["departure_date"], trip["arrival_before"], trip["cabin_preference"],
             json.dumps(prefs, sort_keys=True), status, _iso(now), trip_id))
    return changes, issues, bool(changes)


# ------------------------------------------------------------------ decision + execution (phase C)

@dataclass
class Decision:
    action: str
    extras: dict = field(default_factory=dict)
    booking_id: int | None = None
    approval_id: int | None = None
    manager: dict | None = None            # set when a manager approval request email must be composed
    manager_extras: dict = field(default_factory=dict)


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


def _try_book(conn, trip, ev, result, now) -> Decision:
    res = booking_service.book_flight(conn, trip["id"], ev.flight.id, now)
    if res.success:
        return Decision("booking_confirmed", {"booking": {"confirmed": True, "booking_id": res.booking_id, "simulated": True,
                        "flight": option_view(res.evaluation, 1) | {"option_number": None}}}, booking_id=res.booking_id)
    return _failed_booking(conn, trip, res, now)


def _failed_booking(conn, trip, res, now) -> Decision:
    fresh = evaluate_trip_options(conn, trip["id"], now=now)
    pool = fresh.compliant_options or fresh.approval_options
    views = _propose(conn, trip, pool[:3], now) if pool else []
    return Decision("booking_failed", {"booking": {"confirmed": False, "failure_reason": res.reason, "failure_detail": res.message},
                                       "options": views, "outcome": fresh.outcome})


def _request_approval(conn, trip, emp, ev, now) -> Decision:
    manager = queries.get_employee(conn, emp["manager_id"])
    if not manager:
        return Decision("approval_unavailable", {"notes": ["The employee has no manager on file, so approval cannot be requested."]})
    violations = [r.explanation for r in ev.policy_results if r.result == "failed"]
    flight = option_view(ev, 1)
    row = fetch_one(conn, "SELECT * FROM approvals WHERE trip_id = ? AND trip_revision = ? AND flight_id = ? AND approver_id = ?",
                    (trip["id"], trip["revision"], ev.flight.id, manager["id"]))
    if row and row["status"] == "approved":
        res = booking_service.book_flight(conn, trip["id"], ev.flight.id, now)
        if res.success:
            return Decision("booking_confirmed", {"booking": {"confirmed": True, "booking_id": res.booking_id, "simulated": True,
                            "flight": option_view(res.evaluation, 1)}, "notes": ["Booked under an existing manager approval."]}, booking_id=res.booking_id)
        return _failed_booking(conn, trip, res, now)
    if row and row["status"] == "rejected":
        return Decision("approval_already_decided", {"approval": {"approval_id": row["id"], "status": "rejected", "manager": manager["name"],
                                                                   "flight": flight, "exceptions": violations}})
    if row:
        return Decision("approval_already_pending", {"approval": {"approval_id": row["id"], "status": "pending", "manager": manager["name"],
                                                                   "flight": flight, "exceptions": violations}}, approval_id=row["id"])
    approval_id = execute(conn, "INSERT INTO approvals (trip_id, trip_revision, flight_id, approver_id, status, reason, created_at) "
                                "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                          (trip["id"], trip["revision"], ev.flight.id, manager["id"], " ".join(violations), _iso(now)))
    conn.execute("UPDATE trips SET status = 'awaiting_approval', updated_at = ? WHERE id = ?", (_iso(now), trip["id"]))
    record_event(conn, "approval.requested", {"trip_id": trip["id"], "approval_id": approval_id, "flight_id": ev.flight.id,
                                              "approver_id": manager["id"], "exceptions": violations}, _iso(now))
    approval = {"approval_id": approval_id, "status": "pending", "manager": manager["name"], "flight": flight, "exceptions": violations}
    return Decision("approval_requested", {"approval": approval}, approval_id=approval_id, manager=manager,
                    manager_extras={"employee_name": emp["name"], "approval": approval, "trip_summary": trip_state(trip)})


def decide_and_execute(conn, thread: dict, emp: dict, interp: llm.EmailInterpretation, now: datetime) -> Decision:
    trip_id = thread["trip_id"]
    trip = queries.get_trip(conn, trip_id)
    base = {"requested_intent": interp.intent, "request_summary": interp.summary}

    # An existing reservation is never touched by an ordinary email (modification/cancellation execution comes later).
    if trip["booking"] and trip["booking"]["status"] == "confirmed":
        flight = queries.get_flight(conn, trip["booking"]["flight_id"])
        return Decision("booked_trip_no_change", base | {
            "booking": {"confirmed": True, "booking_id": trip["booking"]["id"], "simulated": True, "flight": flight_view(flight),
                        "price_paid_usd": usd(round(trip["booking"]["booked_price"] * 100))},
            "notes": ["The existing reservation was preserved. Changing or cancelling a booking by email is not supported yet."]})

    changes, issues, rev_changed = apply_interpretation(conn, trip_id, interp, now)
    record_event(conn, "agent.interpreted", {"trip_id": trip_id, "thread_id": thread["id"], "intent": interp.intent,
                                             "authorizes_booking": interp.authorizes_booking, "selected_flight_id": interp.selected_flight_id,
                                             "summary": interp.summary, "changes": changes, "issues": issues,
                                             "trip_revision": trip["revision"] + (1 if rev_changed else 0)}, _iso(now))
    trip = queries.get_trip(conn, trip_id)
    base["changes"] = changes
    if issues:
        return Decision("clarify_request", base | {"issues": issues, "trip": trip_state(trip)})
    if interp.intent == "cancel_trip":
        return Decision("unsupported_request", base | {"notes": ["Cancelling a trip request by email is not supported yet."]})
    if interp.intent == "unclear" and not changes and not interp.selected_flight_id:
        return Decision("clarify_request", base | {"issues": ["The request was unclear."], "trip": trip_state(trip)})

    result = evaluate_trip_options(conn, trip_id, now=now)
    common = base | {"outcome": result.outcome, "reference_fare": result.reference_fare.explanation if result.reference_fare else None}
    prop = latest_proposal(conn, trip_id)
    valid_prop = prop if prop and prop["trip_revision"] == trip["revision"] else None

    # --- resolve which proposed flight the employee chose (always against the stored proposal, never a fresh ranking)
    selected, problem = None, None
    if interp.selected_flight_id is not None:
        if rev_changed:
            problem = "selection_ignored_constraints_changed"
        elif valid_prop and interp.selected_flight_id in valid_prop["flight_ids"]:
            selected = interp.selected_flight_id
        else:
            problem = "selected_flight_not_in_proposal"
    elif (interp.authorizes_booking or interp.intent in ("select_flight", "confirm_booking")) and valid_prop and len(valid_prop["flight_ids"]) == 1:
        selected = valid_prop["flight_ids"][0]

    if problem:
        pool = result.compliant_options or result.approval_options
        views = _propose(conn, trip, pool[:3], now) if pool else []
        return Decision("clarify_selection", common | {"options": views, "notes": [problem]})
    if (interp.intent in ("select_flight", "confirm_booking")) and selected is None and valid_prop and len(valid_prop["flight_ids"]) > 1 \
            and not interp.authorizes_booking and result.outcome != "missing_information":
        return Decision("clarify_selection", common | {"options": _proposal_views(conn, valid_prop), "notes": ["which_option_unclear"]})

    if selected is not None:
        ev = _find(result, selected)
        if ev is None or ev.classification == "ineligible":
            return _failed_booking(conn, trip, booking_service.BookingResult(
                False, "not_bookable", "The selected flight can no longer be booked for the current trip constraints."), now)
        return _request_approval(conn, trip, emp, ev, now) if ev.classification == "requires_approval" else _try_book(conn, trip, ev, result, now)

    if result.outcome == "missing_information":
        return Decision("ask_missing_information", common | {"missing_fields": result.missing_fields, "trip": trip_state(trip)})
    if result.outcome == "no_viable_flights":
        return Decision("explain_no_viable_flights", common | {
            "reasons": [r.message for r in result.reasons + result.filtering_reasons], "trip": trip_state(trip)})
    if result.outcome == "compliant_options_available":
        if interp.authorizes_booking:
            return _try_book(conn, trip, result.compliant_options[0], result, now)
        return Decision("propose_options", common | {"options": _propose(conn, trip, result.compliant_options[:3], now)})
    # policy_exception_required
    best = result.approval_options[0]
    if interp.authorizes_booking:
        return _request_approval(conn, trip, emp, best, now)
    return Decision("propose_exception", common | {
        "options": _propose(conn, trip, result.approval_options[:3], now),
        "why_no_compliant_option": [r.message for r in result.reasons], "best_exception_option_number": 1})


# ------------------------------------------------------------------ orchestrator

def _context(conn, action: str, thread: dict, recipient: dict, role: str, trip_id: int, extras: dict, now: datetime, required=()) -> dict:
    ctx = {"action": action, "recipient": {"name": recipient["name"], "email": recipient["email"], "role": role},
           "thread_subject": thread["subject"], "current_time": _iso(now),
           "trip": trip_state(queries.get_trip(conn, trip_id)), **extras, "required_text": list(required)}
    if role == "employee":
        ctx["conversation_tail"] = _history(conn, thread["id"], limit=6)
    return ctx


def _enforce(email: llm.ComposedEmail, required: list[str]) -> llm.ComposedEmail:
    missing = [t for t in required if t not in email.body]
    return email.model_copy(update={"body": email.body.rstrip() + "\n\n" + "\n".join(missing)}) if missing else email


def _log_error(thread_id, trip_id, phase, err, committed, now):
    with get_db() as conn:
        record_event(conn, "agent.error", {"thread_id": thread_id, "trip_id": trip_id, "phase": phase, "error": str(err),
                                           "state_committed": committed}, _iso(now))


def handle_incoming_email(*, body: str, thread_id: int | None = None, employee_id: int | None = None, subject: str | None = None,
                          external_id: str | None = None, now: datetime | None = None) -> WorkflowResult:
    """Process one inbound email end to end. Pass thread_id for a reply, or employee_id+subject to open a new thread and trip."""
    if not body or not body.strip():
        raise WorkflowError("Email body is empty.")
    llm.ensure_configured()  # fail before persisting anything if the LLM is unavailable
    now = now or clock()

    # A: persist inbound
    with get_db(immediate=True) as conn:
        if external_id:
            dup = fetch_one(conn, "SELECT id, thread_id FROM messages WHERE external_id = ?", (external_id,))
            if dup:
                t = fetch_one(conn, "SELECT trip_id FROM threads WHERE id = ?", (dup["thread_id"],))
                return WorkflowResult(thread_id=dup["thread_id"], trip_id=t["trip_id"], inbound_message_id=dup["id"],
                                      action="duplicate_ignored", duplicate=True)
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
        prop = _proposal_views(conn, latest_proposal(conn, trip_id))
        args = dict(email={"sender": emp["email"], "body": body.strip()}, trip_state=trip_state(trip),
                    history=_history(conn, thread_id, exclude_id=inbound_id), previous_proposal=prop,
                    supported_airports={k: {"city": v["city"], "utc_offset": v["utc_offset"]} for k, v in load_airports().items()},
                    email_time=_iso(now), demo_clock=_iso(demo_now()))
    try:
        interp = llm.interpret_email(**args)
    except (llm.LLMError, llm.LLMConfigError) as e:
        _log_error(thread_id, trip_id, "interpret", e, False, now)
        raise

    # C: decide and execute (atomic)
    with get_db(immediate=True) as conn:
        decision = decide_and_execute(conn, thread, emp, interp, now)
        record_event(conn, "agent.decision", {"trip_id": trip_id, "thread_id": thread_id, "action": decision.action,
                                              "outcome": decision.extras.get("outcome"), "booking_id": decision.booking_id,
                                              "approval_id": decision.approval_id,
                                              "option_flight_ids": [o["flight_id"] for o in decision.extras.get("options", [])]}, _iso(now))

    # D: compose (state is already committed; a failure here must not undo or repeat it)
    try:
        with get_db() as conn:
            employee_ctx = _context(conn, decision.action, thread, emp, "employee", trip_id, decision.extras, now)
            employee_email = llm.compose_email(employee_ctx)
            manager_email, required = None, []
            if decision.manager:
                required = [f"To respond, reply to this email with APPROVE {decision.approval_id} or REJECT {decision.approval_id}."]
                mctx = _context(conn, "manager_approval_request", thread, decision.manager, "manager", trip_id,
                                decision.manager_extras, now, required)
                manager_email = _enforce(llm.compose_email(mctx), required)
    except (llm.LLMError, llm.LLMConfigError) as e:
        _log_error(thread_id, trip_id, "compose", e, True, now)
        raise

    # E: persist outgoing
    sent_at = _iso(now + timedelta(seconds=1))
    with get_db(immediate=True) as conn:
        out_id = execute(conn, "INSERT INTO messages (thread_id, sender, recipient, body, direction, created_at, subject) "
                               "VALUES (?, ?, ?, ?, 'outbound', ?, ?)",
                         (thread_id, AGENT_EMAIL, emp["email"], employee_email.body.strip(), sent_at, employee_email.subject.strip()))
        record_event(conn, "email.sent", {"message_id": out_id, "thread_id": thread_id, "trip_id": trip_id, "action": decision.action,
                                          "subject": employee_email.subject}, sent_at)
        outbox_ids = []
        if manager_email:
            oid = execute(conn, "INSERT INTO outbox (kind, trip_id, thread_id, approval_id, recipient, subject, body, created_at) "
                                "VALUES ('manager_approval_request', ?, ?, ?, ?, ?, ?, ?)",
                          (trip_id, thread_id, decision.approval_id, decision.manager["email"], manager_email.subject.strip(),
                           manager_email.body.strip(), sent_at))
            outbox_ids.append(oid)
            record_event(conn, "outbox.queued", {"outbox_id": oid, "trip_id": trip_id, "approval_id": decision.approval_id,
                                                 "recipient": decision.manager["email"], "subject": manager_email.subject,
                                                 "body": manager_email.body}, sent_at)
    return WorkflowResult(thread_id=thread_id, trip_id=trip_id, inbound_message_id=inbound_id, outbound_message_id=out_id,
                          action=decision.action, booking_id=decision.booking_id, approval_id=decision.approval_id, outbox_ids=outbox_ids)
