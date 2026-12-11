"""Deterministic, transactional (simulated) booking, replacement and cancellation. No LLM involvement, no email knowledge.

Call inside `with get_db(immediate=True) as conn:`. Every operation runs in a SAVEPOINT, so if any step fails the
whole operation is rolled back and the trip keeps exactly the state it had (an original reservation is never lost).

Simulated provider assumptions: no exchange fees, and cancellations are fully refunded with no fee.
"""
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime

from ..database import execute, fetch_one, record_event
from ..models import FlightEvaluation
from .airports import parse_dt
from .options import evaluate_trip_options
from .policy import to_cents


@dataclass
class BookingResult:
    success: bool
    reason: str | None = None        # machine-readable failure code
    message: str | None = None       # human-readable fact
    booking_id: int | None = None
    flight_id: int | None = None
    price_cents: int | None = None
    evaluation: FlightEvaluation | None = None
    original_booking_id: int | None = None
    original_flight_id: int | None = None
    original_price_cents: int | None = None
    incremental_cost_cents: int | None = None
    details: dict = field(default_factory=dict)


class _Abort(Exception):
    def __init__(self, result: BookingResult):
        self.result = result


def _iso(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextmanager
def _atomic(conn):
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT booking_op")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO booking_op")
        conn.execute("RELEASE booking_op")
        raise
    else:
        conn.execute("RELEASE booking_op")


def _restore_seat(conn, flight_id: int, now: datetime) -> bool:
    """Give a seat back unless the flight has already departed."""
    f = fetch_one(conn, "SELECT departure_time, status FROM flights WHERE id = ?", (flight_id,))
    if f and f["status"] != "cancelled" and parse_dt(f["departure_time"]) > now:  # a cancelled flight's seats are not operational inventory
        conn.execute("UPDATE flights SET available_seats = available_seats + 1 WHERE id = ?", (flight_id,))
        return True
    return False


def invalidate_pending_approvals(conn, trip_id: int, reason: str, now: datetime) -> list[int]:
    ids = [r["id"] for r in conn.execute("SELECT id FROM approvals WHERE trip_id = ? AND status = 'pending'", (trip_id,))]
    for aid in ids:
        conn.execute("UPDATE approvals SET status = 'invalidated', invalidated_reason = ?, decided_at = ? WHERE id = ?", (reason, _iso(now), aid))
        record_event(conn, "approval.invalidated", {"trip_id": trip_id, "approval_id": aid, "reason": reason}, _iso(now))
    return ids


def _find_authorizing_approval(conn, trip: dict, flight_id: int, kind: str, replaces: int | None, approval_id: int | None) -> dict | None:
    sql = ("SELECT * FROM approvals WHERE trip_id = ? AND trip_revision = ? AND flight_id = ? AND status = 'approved' "
           "AND executed_booking_id IS NULL AND authorization_json IS NOT NULL AND kind = ? AND replaces_booking_id IS ?")
    params: list = [trip["id"], trip["revision"], flight_id, kind, replaces]
    if approval_id is not None:
        sql += " AND id = ?"
        params.append(approval_id)
    return fetch_one(conn, sql + " ORDER BY id DESC LIMIT 1", params)


def _revalidate(conn, trip: dict, flight_id: int, now: datetime, policy: dict | None, kind: str, replaces: int | None,
                approval_id: int | None) -> tuple[FlightEvaluation | None, dict | None, BookingResult | None]:
    """Fresh evaluation of the flight against current data. Returns (evaluation, approval, failure)."""
    result = evaluate_trip_options(conn, trip["id"], now=now, **({"policy": policy} if policy else {}))
    ev = next((e for e in result.compliant_options + result.approval_options + result.ineligible_options if e.flight.id == flight_id), None)
    if ev is None:
        return None, None, BookingResult(False, "flight_not_found", "That flight is no longer a candidate for this trip.", flight_id=flight_id)
    if ev.classification == "ineligible":
        why = "; ".join([c.explanation for c in ev.hard_constraint_failures] + [r.explanation for r in ev.policy_results if r.non_overridable])
        return ev, None, BookingResult(False, "ineligible", f"The flight can no longer be booked: {why}", flight_id=flight_id, evaluation=ev)
    approval = None
    if ev.classification == "requires_approval":
        approval = _find_authorizing_approval(conn, trip, flight_id, kind, replaces, approval_id)
        if not approval:
            return ev, None, BookingResult(False, "approval_required", "This flight requires manager approval, which has not been granted.",
                                           flight_id=flight_id, evaluation=ev)
    return ev, approval, None


def book_flight(conn, trip_id: int, flight_id: int, now: datetime, policy: dict | None = None, approval_id: int | None = None) -> BookingResult:
    """Create the first confirmed booking for a trip."""
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        return BookingResult(False, "trip_not_found", f"Trip {trip_id} does not exist.")
    if trip["status"] in ("booked", "cancelled") or fetch_one(conn, "SELECT id FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip_id,)):
        return BookingResult(False, "already_booked", "This trip already has a confirmed reservation; it was left unchanged.")
    ev, approval, fail = _revalidate(conn, trip, flight_id, now, policy, "new_booking", None, approval_id)
    if fail:
        return fail
    try:
        with _atomic(conn):
            cur = conn.execute("UPDATE flights SET available_seats = available_seats - 1 WHERE id = ? AND available_seats >= 1", (flight_id,))
            if cur.rowcount != 1:
                raise _Abort(BookingResult(False, "sold_out", "The last seat on this flight was just taken.", flight_id=flight_id, evaluation=ev))
            price = fetch_one(conn, "SELECT price FROM flights WHERE id = ?", (flight_id,))["price"]
            booking_id = execute(conn, "INSERT INTO bookings (trip_id, flight_id, booked_price, status, created_at) VALUES (?, ?, ?, 'confirmed', ?)",
                                 (trip_id, flight_id, price, _iso(now)))
            conn.execute("UPDATE trips SET status = 'booked', updated_at = ? WHERE id = ?", (_iso(now), trip_id))
            if approval:
                conn.execute("UPDATE approvals SET executed_booking_id = ? WHERE id = ?", (booking_id, approval["id"]))
            record_event(conn, "booking.confirmed", {"booking_id": booking_id, "trip_id": trip_id, "flight_id": flight_id, "booked_price": price,
                                                     "trip_revision": trip["revision"], "approval_id": approval["id"] if approval else None}, _iso(now))
    except _Abort as a:
        return a.result
    except Exception as e:  # rolled back by _atomic
        return BookingResult(False, "execution_error", f"The booking could not be completed and was rolled back: {e}", flight_id=flight_id)
    return BookingResult(True, booking_id=booking_id, flight_id=flight_id, price_cents=to_cents(price), evaluation=ev)


def replace_booking(conn, trip_id: int, flight_id: int, now: datetime, *, expected_booking_id: int,
                    approval_id: int | None = None, policy: dict | None = None) -> BookingResult:
    """Atomically swap the active reservation for another flight (voluntary change or, later, a disruption replacement)."""
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        return BookingResult(False, "trip_not_found", f"Trip {trip_id} does not exist.")
    original = fetch_one(conn, "SELECT * FROM bookings WHERE id = ? AND trip_id = ? AND status = 'confirmed'", (expected_booking_id, trip_id))
    if not original:
        return BookingResult(False, "original_booking_changed", "The reservation being replaced is no longer active; nothing was changed.")
    if original["flight_id"] == flight_id:
        return BookingResult(False, "same_flight", "The selected flight is the one already booked; nothing was changed.", flight_id=flight_id)
    ev, approval, fail = _revalidate(conn, trip, flight_id, now, policy, "replacement", expected_booking_id, approval_id)
    if fail:
        fail.original_booking_id = expected_booking_id
        return fail
    orig_cents = to_cents(original["booked_price"])
    try:
        with _atomic(conn):
            cur = conn.execute("UPDATE flights SET available_seats = available_seats - 1 WHERE id = ? AND available_seats >= 1", (flight_id,))
            if cur.rowcount != 1:
                raise _Abort(BookingResult(False, "sold_out", "The last seat on the replacement flight was just taken.", flight_id=flight_id, evaluation=ev))
            price = fetch_one(conn, "SELECT price FROM flights WHERE id = ?", (flight_id,))["price"]
            new_cents = to_cents(price)
            conn.execute("UPDATE bookings SET status = 'replaced', closed_at = ? WHERE id = ? AND status = 'confirmed'", (_iso(now), expected_booking_id))
            rec = fetch_one(conn, "SELECT * FROM recoveries WHERE trip_id = ? AND booking_id = ? AND status = 'open'", (trip_id, expected_booking_id))
            change = {"original_booking_id": expected_booking_id, "original_flight_id": original["flight_id"], "replacement_flight_id": flight_id,
                      "original_fare_cents": orig_cents, "new_fare_cents": new_cents, "incremental_cost_cents": new_cents - orig_cents,
                      "approval_id": approval["id"] if approval else None}
            if rec:  # involuntary replacement: record the link to the disruption
                change |= {"disruption_id": rec["disruption_id"], "recovery_id": rec["id"], "involuntary": True}
            new_id = execute(conn, "INSERT INTO bookings (trip_id, flight_id, booked_price, status, created_at, replaces_booking_id, change_json) "
                                   "VALUES (?, ?, ?, 'confirmed', ?, ?, ?)", (trip_id, flight_id, price, _iso(now), expected_booking_id, json.dumps(change)))
            conn.execute("UPDATE bookings SET replaced_by_booking_id = ? WHERE id = ?", (new_id, expected_booking_id))
            change["seat_restored_on_original"] = _restore_seat(conn, original["flight_id"], now)
            conn.execute("UPDATE bookings SET change_json = ? WHERE id = ?", (json.dumps(change), new_id))
            conn.execute("UPDATE trips SET status = 'booked', updated_at = ? WHERE id = ?", (_iso(now), trip_id))
            if approval:
                conn.execute("UPDATE approvals SET executed_booking_id = ? WHERE id = ?", (new_id, approval["id"]))
            if rec:
                conn.execute("UPDATE recoveries SET status = 'resolved', resolution = 'replaced', resolution_booking_id = ?, closed_at = ? WHERE id = ?",
                             (new_id, _iso(now), rec["id"]))
            record_event(conn, "booking.replaced", {"trip_id": trip_id, "booking_id": new_id, "trip_revision": trip["revision"], **change}, _iso(now))
    except _Abort as a:
        a.result.original_booking_id = expected_booking_id
        return a.result
    except Exception as e:  # rolled back by _atomic: the original reservation is untouched
        return BookingResult(False, "execution_error", f"The change could not be completed and was rolled back; the original reservation is unchanged: {e}",
                             flight_id=flight_id, original_booking_id=expected_booking_id)
    return BookingResult(True, booking_id=new_id, flight_id=flight_id, price_cents=new_cents, evaluation=ev, original_booking_id=expected_booking_id,
                         original_flight_id=original["flight_id"], original_price_cents=orig_cents, incremental_cost_cents=new_cents - orig_cents, details=change)


@dataclass
class CancelResult:
    success: bool
    already_cancelled: bool = False
    cancelled_booking_id: int | None = None
    flight_id: int | None = None
    refund_cents: int = 0          # simulated: full refund, no fee
    seat_restored: bool = False
    invalidated_approval_ids: list[int] = field(default_factory=list)
    message: str | None = None


def cancel_trip(conn, trip_id: int, now: datetime) -> CancelResult:
    """Cancel the trip and its active booking. Idempotent: cancelling a cancelled trip changes nothing."""
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        return CancelResult(False, message=f"Trip {trip_id} does not exist.")
    if trip["status"] == "cancelled":
        return CancelResult(True, already_cancelled=True)
    try:
        with _atomic(conn):
            active = fetch_one(conn, "SELECT * FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip_id,))
            res = CancelResult(True)
            if active:
                conn.execute("UPDATE bookings SET status = 'cancelled', closed_at = ? WHERE id = ?", (_iso(now), active["id"]))
                res.cancelled_booking_id, res.flight_id = active["id"], active["flight_id"]
                res.refund_cents = to_cents(active["booked_price"])
                res.seat_restored = _restore_seat(conn, active["flight_id"], now)
                record_event(conn, "booking.cancelled", {"trip_id": trip_id, "booking_id": active["id"], "flight_id": active["flight_id"],
                                                         "refund_cents": res.refund_cents, "seat_restored": res.seat_restored}, _iso(now))
            res.invalidated_approval_ids = invalidate_pending_approvals(conn, trip_id, "trip_cancelled", now)
            conn.execute("UPDATE recoveries SET status = 'closed', resolution = 'trip_cancelled', closed_at = ? WHERE trip_id = ? AND status = 'open'", (_iso(now), trip_id))
            # revision bump also makes every stored proposal stale
            conn.execute("UPDATE trips SET status = 'cancelled', revision = revision + 1, updated_at = ? WHERE id = ?", (_iso(now), trip_id))
            record_event(conn, "trip.cancelled", {"trip_id": trip_id, "had_booking": bool(active)}, _iso(now))
            return res
    except Exception as e:
        return CancelResult(False, message=f"The cancellation could not be completed and was rolled back: {e}")
