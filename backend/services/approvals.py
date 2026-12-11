"""Manager approval lifecycle, fully deterministic (no LLM decides anything financial).

create_approval()            snapshot the exact terms the manager is asked to approve + the employee's authorization
parse_manager_command()      strict "APPROVE <id>" / "REJECT <id>" parsing (own line, quoted text ignored)
process_manager_decision()   validate sender/approval/trip/revision/terms, then reject, invalidate, or approve + execute
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from ..database import execute, fetch_one, record_event
from ..models import FlightEvaluation
from . import booking as booking_service
from .options import evaluate_trip_options

_COMMAND = re.compile(r"^(APPROVE|REJECT)\s+#?(\d+)\s*[.!]?$", re.I)


def _iso(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def snapshot_exceptions(ev: FlightEvaluation) -> list[dict]:
    return [{"rule_id": r.rule_id, "exception_amount_cents": r.exception_amount_cents, "explanation": r.explanation}
            for r in ev.policy_results if r.result == "failed"]


def create_approval(conn, trip: dict, manager: dict, ev: FlightEvaluation, kind: str, replaces_booking_id: int | None,
                    authorization: dict, now: datetime) -> int:
    exceptions = snapshot_exceptions(ev)
    approval_id = execute(
        conn,
        "INSERT INTO approvals (trip_id, trip_revision, flight_id, approver_id, status, reason, created_at, kind, replaces_booking_id, "
        "approved_price_cents, exceptions_json, authorization_json, manager_email_status) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (trip["id"], trip["revision"], ev.flight.id, manager["id"], " ".join(e["explanation"] for e in exceptions), _iso(now), kind,
         replaces_booking_id, ev.price_cents, json.dumps(exceptions), json.dumps(authorization)))
    record_event(conn, "approval.requested", {"trip_id": trip["id"], "approval_id": approval_id, "flight_id": ev.flight.id, "kind": kind,
                                              "approver_id": manager["id"], "price_cents": ev.price_cents,
                                              "exceptions": [e["explanation"] for e in exceptions]}, _iso(now))
    return approval_id


def parse_manager_command(body: str) -> tuple[str, int] | str:
    """Returns (VERB, approval_id), or an error code: 'no_command' / 'ambiguous_command'."""
    found = set()
    for line in body.splitlines():
        line = line.strip()
        if line.startswith(">"):
            continue
        m = _COMMAND.match(line)
        if m:
            found.add((m.group(1).upper(), int(m.group(2))))
    if not found:
        return "no_command"
    return found.pop() if len(found) == 1 else "ambiguous_command"


@dataclass
class ManagerOutcome:
    status: str                      # refused | rejected | approved_executed | invalidated | needs_employee_confirmation
    reason: str | None = None
    message: str | None = None
    approval: dict | None = None
    trip_id: int | None = None
    booking: "booking_service.BookingResult | None" = None
    details: dict = field(default_factory=dict)


def _refuse(conn, now, reason, message, sender, approval=None) -> ManagerOutcome:
    record_event(conn, "approval.command_refused", {"trip_id": approval["trip_id"] if approval else None, "approval_id": approval["id"] if approval else None,
                                                    "sender": sender, "reason": reason, "message": message}, _iso(now))
    return ManagerOutcome("refused", reason, message, approval, approval["trip_id"] if approval else None)


def _invalidate(conn, ap, now, reason, message, status="invalidated", details=None) -> ManagerOutcome:
    conn.execute("UPDATE approvals SET status = 'invalidated', invalidated_reason = ?, decided_at = ? WHERE id = ?", (reason, _iso(now), ap["id"]))
    record_event(conn, "approval.invalidated", {"trip_id": ap["trip_id"], "approval_id": ap["id"], "reason": reason, "message": message, **(details or {})}, _iso(now))
    return ManagerOutcome(status, reason, message, fetch_one(conn, "SELECT * FROM approvals WHERE id = ?", (ap["id"],)), ap["trip_id"], details=details or {})


def process_manager_decision(conn, sender: str, body: str, now: datetime, trip_id: int | None = None) -> ManagerOutcome:
    """Run inside get_db(immediate=True). All checks and the resulting booking happen in this one transaction."""
    sender = (sender or "").strip().lower()
    record_event(conn, "manager.email_received", {"sender": sender, "body": body.strip(), "trip_id": trip_id}, _iso(now))
    cmd = parse_manager_command(body)
    if isinstance(cmd, str):
        msg = {"no_command": "No command found. Reply with exactly APPROVE <id> or REJECT <id> on its own line.",
               "ambiguous_command": "More than one command found. Reply with a single APPROVE <id> or REJECT <id>."}[cmd]
        return _refuse(conn, now, cmd, msg, sender)
    verb, approval_id = cmd
    ap = fetch_one(conn, "SELECT * FROM approvals WHERE id = ?", (approval_id,))
    if not ap:
        return _refuse(conn, now, "approval_not_found", f"Approval {approval_id} does not exist.", sender)
    manager = fetch_one(conn, "SELECT id, name, email FROM employees WHERE id = ?", (ap["approver_id"],))
    if sender != manager["email"].lower():
        return _refuse(conn, now, "unauthorized_sender", f"{sender} is not the assigned approver for approval {approval_id}.", sender, ap)
    if trip_id is not None and ap["trip_id"] != trip_id:
        return _refuse(conn, now, "wrong_trip", f"Approval {approval_id} does not belong to trip {trip_id}.", sender, ap)
    if ap["status"] != "pending":
        return _refuse(conn, now, "not_pending", f"Approval {approval_id} is already {ap['status']}; no action was taken.", sender, ap)

    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (ap["trip_id"],))
    if trip["status"] == "cancelled":
        return _invalidate(conn, ap, now, "trip_cancelled", "The trip was cancelled.")
    if ap["trip_revision"] != trip["revision"]:
        return _invalidate(conn, ap, now, "trip_revision_changed",
                           f"The trip changed (revision {ap['trip_revision']} -> {trip['revision']}) after this approval was requested.")
    if ap["authorization_json"] is None or ap["approved_price_cents"] is None:
        return _invalidate(conn, ap, now, "missing_employee_authorization",
                           "This approval has no record that the employee authorized the booking, so it cannot be executed.",
                           status="needs_employee_confirmation")

    if verb == "REJECT":
        conn.execute("UPDATE approvals SET status = 'rejected', decided_at = ?, decided_by = ? WHERE id = ?", (_iso(now), sender, ap["id"]))
        record_event(conn, "approval.rejected", {"trip_id": trip["id"], "approval_id": ap["id"], "decided_by": sender, "flight_id": ap["flight_id"]}, _iso(now))
        return ManagerOutcome("rejected", approval=fetch_one(conn, "SELECT * FROM approvals WHERE id = ?", (ap["id"],)), trip_id=trip["id"])

    # ---- APPROVE: revalidate everything before any money moves
    active = fetch_one(conn, "SELECT * FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip["id"],))
    if ap["kind"] == "replacement":
        if not active or active["id"] != ap["replaces_booking_id"]:
            return _invalidate(conn, ap, now, "original_reservation_changed", "The reservation this change would replace is no longer active.")
    elif active:
        return _invalidate(conn, ap, now, "trip_already_booked", "The trip already has a confirmed reservation.")
    result = evaluate_trip_options(conn, trip["id"], now=now)
    ev = next((e for e in result.compliant_options + result.approval_options + result.ineligible_options if e.flight.id == ap["flight_id"]), None)
    if ev is None or ev.classification == "ineligible":
        why = ("no longer a candidate" if ev is None else
               "; ".join([c.explanation for c in ev.hard_constraint_failures] + [r.explanation for r in ev.policy_results if r.non_overridable]))
        return _invalidate(conn, ap, now, "flight_no_longer_eligible", f"The flight can no longer be booked: {why}")
    if ev.price_cents != ap["approved_price_cents"]:
        return _invalidate(conn, ap, now, "fare_changed",
                           f"The fare changed from {ap['approved_price_cents'] / 100:.2f} to {ev.price_cents / 100:.2f} since approval was requested.",
                           details={"approved_price_cents": ap["approved_price_cents"], "current_price_cents": ev.price_cents})
    snap = {e["rule_id"]: e["exception_amount_cents"] for e in json.loads(ap["exceptions_json"] or "[]")}
    worse = [r.rule_id for r in ev.policy_results if r.result == "failed" and (r.rule_id not in snap or r.exception_amount_cents > snap[r.rule_id])]
    if worse:
        return _invalidate(conn, ap, now, "exceptions_changed", f"Policy exceptions changed since approval was requested: {', '.join(worse)}.",
                           details={"changed_rules": worse})

    conn.execute("UPDATE approvals SET status = 'approved', decided_at = ?, decided_by = ? WHERE id = ?", (_iso(now), sender, ap["id"]))
    if ap["kind"] == "replacement":
        res = booking_service.replace_booking(conn, trip["id"], ap["flight_id"], now, expected_booking_id=ap["replaces_booking_id"], approval_id=ap["id"])
    else:
        res = booking_service.book_flight(conn, trip["id"], ap["flight_id"], now, approval_id=ap["id"])
    if not res.success:
        return _invalidate(conn, ap, now, f"execution_failed:{res.reason}", res.message or "The booking could not be executed.", details={"failure": res.reason})
    record_event(conn, "approval.approved", {"trip_id": trip["id"], "approval_id": ap["id"], "decided_by": sender, "flight_id": ap["flight_id"],
                                             "booking_id": res.booking_id, "kind": ap["kind"], "price_cents": res.price_cents}, _iso(now))
    return ManagerOutcome("approved_executed", approval=fetch_one(conn, "SELECT * FROM approvals WHERE id = ?", (ap["id"],)), trip_id=trip["id"], booking=res)
