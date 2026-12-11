"""Deterministic flight search: SQL narrows to route + local departure date, Python applies hard constraints.

Approval-gated policies are NOT applied here; only hard constraints remove a flight from consideration.
"""
import sqlite3
from datetime import datetime

from ..database import fetch_all
from ..models import ConstraintCheck, TripConstraints
from .airports import airport_tz, fmt_local, parse_dt

REQUIRED_FIELDS = ("origin", "destination", "departure_date")


def trip_constraints(trip: dict) -> TripConstraints:
    prefs = trip.get("preferences") or {}
    return TripConstraints(
        origin=trip.get("origin"), destination=trip.get("destination"),
        departure_date=trip.get("departure_date"), arrival_before=trip.get("arrival_before"),
        cabin_preference=trip.get("cabin_preference"),
        hard=prefs.get("hard", {}), soft=prefs.get("soft", {}),
    )


def missing_fields(c: TripConstraints) -> list[str]:
    return [f for f in REQUIRED_FIELDS if not getattr(c, f)]


def hard_failures(f: dict, c: TripConstraints, now: datetime) -> list[ConstraintCheck]:
    """Every hard constraint the flight violates (empty list = physically viable)."""
    out: list[ConstraintCheck] = []
    if f["status"] == "cancelled":
        out.append(ConstraintCheck(code="cancelled", explanation=f"{f['flight_number']} is cancelled.", actual=f["status"]))
    if f["available_seats"] < 1:
        out.append(ConstraintCheck(code="sold_out", explanation=f"{f['flight_number']} has no available seats.", threshold=1, actual=f["available_seats"]))
    dep = parse_dt(f["departure_time"])
    if dep <= now:
        out.append(ConstraintCheck(code="already_departed", explanation=f"{f['flight_number']} departed {fmt_local(dep)}, before the current time.", actual=f["departure_time"]))
    if c.arrival_before:
        deadline = parse_dt(c.arrival_before, airport_tz(f["destination"]))
        arr = parse_dt(f["arrival_time"])
        if arr > deadline:  # aware datetimes: correct across timezones and overnight arrivals
            out.append(ConstraintCheck(code="arrives_after_deadline",
                       explanation=f"Arrives {fmt_local(arr)}, after the required deadline of {fmt_local(deadline)}.",
                       threshold=deadline.isoformat(), actual=arr.isoformat()))
    h, local_time = c.hard, f["departure_time"][11:16]
    if h.get("earliest_departure") and local_time < h["earliest_departure"]:
        out.append(ConstraintCheck(code="departs_before_earliest", explanation=f"Departs {local_time} local, before the traveler's earliest acceptable {h['earliest_departure']}.", threshold=h["earliest_departure"], actual=local_time))
    if h.get("latest_departure") and local_time > h["latest_departure"]:
        out.append(ConstraintCheck(code="departs_after_latest", explanation=f"Departs {local_time} local, after the traveler's latest acceptable {h['latest_departure']}.", threshold=h["latest_departure"], actual=local_time))
    allowed = [a.lower() for a in h.get("airlines_allowed", [])]
    if allowed and f["airline"].lower() not in allowed:
        out.append(ConstraintCheck(code="airline_not_allowed", explanation=f"{f['airline']} is not among the traveler's required airlines.", threshold=h["airlines_allowed"], actual=f["airline"]))
    if f["airline"].lower() in [a.lower() for a in h.get("airlines_excluded", [])]:
        out.append(ConstraintCheck(code="airline_excluded", explanation=f"The traveler excluded {f['airline']}.", threshold=h["airlines_excluded"], actual=f["airline"]))
    if h.get("required_cabin") and f["cabin"] != h["required_cabin"]:
        out.append(ConstraintCheck(code="cabin_required_by_traveler", explanation=f"The traveler requires {h['required_cabin']}; this fare is {f['cabin']}.", threshold=h["required_cabin"], actual=f["cabin"]))
    return out


def find_candidates(conn: sqlite3.Connection, c: TripConstraints, now: datetime,
                    exclude_flight_ids: tuple[int, ...] = ()) -> list[tuple[dict, list[ConstraintCheck]]]:
    """Flights on the route/local date, each paired with its hard-constraint failures. Raises if required fields are missing."""
    if missing_fields(c):
        raise ValueError(f"missing required fields: {missing_fields(c)}")
    rows = fetch_all(
        conn,
        "SELECT * FROM flights WHERE origin = ? AND destination = ? AND substr(departure_time, 1, 10) = ? "
        "ORDER BY departure_time, id",
        (c.origin.upper(), c.destination.upper(), c.departure_date),
    )
    return [(f, hard_failures(f, c, now)) for f in rows if f["id"] not in exclude_flight_ids]


def search_viable_flights(conn, c: TripConstraints, now: datetime) -> list[dict]:
    """Convenience: only the physically viable flights."""
    return [f for f, fails in find_candidates(conn, c, now) if not fails]


def flight_violations(f: dict, c: TripConstraints, now: datetime) -> list[ConstraintCheck]:
    """Mandatory-requirement violations of a flight an employee already holds (seat count / departed state are irrelevant)."""
    fails = [x for x in hard_failures(f, c, now) if x.code not in ("sold_out", "already_departed")]
    if c.departure_date and f["departure_time"][:10] != c.departure_date:
        fails.append(ConstraintCheck(code="departure_date_changed", threshold=c.departure_date, actual=f["departure_time"][:10],
                                     explanation=f"The flight now departs on {f['departure_time'][:10]}, not the required {c.departure_date}."))
    return fails
