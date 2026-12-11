"""Deterministic, transactional (simulated) booking. No LLM involvement.

Call inside `with get_db(immediate=True) as conn:` so the check-and-book sequence is atomic.
"""
from dataclasses import dataclass
from datetime import datetime

from ..database import execute, fetch_one, record_event
from ..models import FlightEvaluation
from .options import evaluate_trip_options


@dataclass
class BookingResult:
    success: bool
    reason: str | None = None        # machine-readable failure code
    message: str | None = None       # human-readable fact
    booking_id: int | None = None
    flight_id: int | None = None
    price_cents: int | None = None
    evaluation: FlightEvaluation | None = None


def _iso(now: datetime) -> str:
    return now.isoformat().replace("+00:00", "Z")


def book_flight(conn, trip_id: int, flight_id: int, now: datetime, policy: dict | None = None) -> BookingResult:
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        return BookingResult(False, "trip_not_found", f"Trip {trip_id} does not exist.")
    if trip["status"] in ("booked", "cancelled") or fetch_one(conn, "SELECT id FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip_id,)):
        return BookingResult(False, "already_booked", "This trip already has a confirmed reservation; it was left unchanged.")

    # Re-evaluate everything against current data: hard constraints, seats, status, price-based and other policies.
    result = evaluate_trip_options(conn, trip_id, now=now, **({"policy": policy} if policy else {}))
    ev = next((e for e in result.compliant_options + result.approval_options + result.ineligible_options if e.flight.id == flight_id), None)
    if ev is None:
        return BookingResult(False, "flight_not_found", "That flight is no longer a candidate for this trip.", flight_id=flight_id)
    if ev.classification == "ineligible":
        why = "; ".join([c.explanation for c in ev.hard_constraint_failures] + [r.explanation for r in ev.policy_results if r.non_overridable])
        return BookingResult(False, "ineligible", f"The flight can no longer be booked: {why}", flight_id=flight_id, evaluation=ev)
    if ev.classification == "requires_approval":
        ok = fetch_one(conn, "SELECT id FROM approvals WHERE trip_id = ? AND trip_revision = ? AND flight_id = ? AND status = 'approved'",
                       (trip_id, trip["revision"], flight_id))
        if not ok:
            return BookingResult(False, "approval_required", "This flight requires manager approval, which has not been granted.",
                                 flight_id=flight_id, evaluation=ev)

    # Atomic: seat decrement is conditional, so a concurrent booking of the last seat cannot oversell.
    cur = conn.execute("UPDATE flights SET available_seats = available_seats - 1 WHERE id = ? AND available_seats >= 1", (flight_id,))
    if cur.rowcount != 1:
        return BookingResult(False, "sold_out", "The last seat on this flight was just taken.", flight_id=flight_id, evaluation=ev)
    flight = fetch_one(conn, "SELECT price FROM flights WHERE id = ?", (flight_id,))
    booking_id = execute(conn, "INSERT INTO bookings (trip_id, flight_id, booked_price, status, created_at) VALUES (?, ?, ?, 'confirmed', ?)",
                         (trip_id, flight_id, flight["price"], _iso(now)))
    conn.execute("UPDATE trips SET status = 'booked', updated_at = ? WHERE id = ?", (_iso(now), trip_id))
    record_event(conn, "booking.confirmed", {"booking_id": booking_id, "trip_id": trip_id, "flight_id": flight_id,
                                             "booked_price": flight["price"], "trip_revision": trip["revision"]}, _iso(now))
    return BookingResult(True, booking_id=booking_id, flight_id=flight_id, price_cents=ev.price_cents, evaluation=ev)
