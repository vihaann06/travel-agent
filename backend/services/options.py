"""Search + policy evaluation + ranking. Pure deterministic; no writes. Callable without HTTP.

    evaluate_options(conn, constraints, mode=..., existing_booking=...)   # any constraints
    evaluate_trip_options(conn, trip_id)                                   # from a stored trip
"""
import sqlite3
from datetime import datetime

from ..models import (ExistingBooking, FlightEvaluation, OptionCounts, OptionsResult, Reason, ReferenceFare,
                      TripConstraints)
from ..database import fetch_one
from .airports import parse_dt, usd
from .flight_search import find_candidates, missing_fields, trip_constraints
from .policy import PolicyContext, cabin_compliant, evaluate_policies, load_policy, to_cents
from . import queries

MAX_RECOMMENDED = 3


def _preferences(f: dict, c: TripConstraints) -> tuple[list[str], list[str]]:
    """Soft preferences only influence ranking. Returns (matched, missed) for the preferences actually specified."""
    matched, missed = [], []

    def note(ok: bool, label: str):
        (matched if ok else missed).append(label)

    s = c.soft
    if s.get("preferred_airlines"):
        note(f["airline"].lower() in [a.lower() for a in s["preferred_airlines"]], "preferred_airline")
    cabin = s.get("preferred_cabin") or c.cabin_preference
    if cabin:
        note(f["cabin"] == cabin, "preferred_cabin")
    win = s.get("preferred_departure_window")
    if win:
        note(win[0] <= f["departure_time"][11:16] <= win[1], "preferred_departure_time")
    return matched, missed


def _reference(viable: list[dict], policy: dict) -> ReferenceFare | None:
    """Cheapest cabin-compliant viable fare; falls back to cheapest viable. Uses no price-based rule (no circularity)."""
    if not viable:
        return None
    compliant = [f for f in viable if cabin_compliant(f, policy)]
    pool, basis = (compliant, "cheapest_cabin_compliant") if compliant else (viable, "cheapest_viable_fallback")
    best = min(pool, key=lambda f: (to_cents(f["price"]), f["duration_minutes"], f["id"]))
    cents = to_cents(best["price"])
    why = (f"Cheapest physically viable cabin-compliant fare: {best['flight_number']} at {usd(cents)}." if compliant else
           f"No physically viable flight is cabin-compliant; fell back to the cheapest viable fare: {best['flight_number']} at {usd(cents)}.")
    return ReferenceFare(price_cents=cents, flight_id=best["id"], basis=basis, explanation=why)


def _group_reasons(items: list[tuple[dict, list]], ) -> list[Reason]:
    by_code: dict[str, Reason] = {}
    for f, fails in items:
        for chk in fails:
            r = by_code.setdefault(chk.code, Reason(code=chk.code, message=""))
            r.flight_ids.append(f["id"])
            r.message = chk.explanation if len(r.flight_ids) == 1 else f"{len(r.flight_ids)} flights: {chk.code.replace('_', ' ')}."
    return list(by_code.values())


def evaluate_options(conn: sqlite3.Connection, c: TripConstraints, *, now: datetime | None = None, policy: dict | None = None,
                     mode: str = "new_booking", existing_booking: dict | None = None,
                     trip_id: int | None = None, trip_revision: int | None = None) -> OptionsResult:
    from ..seed import demo_now
    now = now or demo_now()
    policy = policy or load_policy()
    existing = (ExistingBooking(booking_id=existing_booking["id"], flight_id=existing_booking["flight_id"],
                                booked_price_cents=to_cents(existing_booking["booked_price"])) if existing_booking else None)
    base = dict(trip_id=trip_id, trip_revision=trip_revision, mode=mode, evaluated_at=now.isoformat().replace("+00:00", "Z"),
                constraints=c, existing_booking=existing)
    empty = OptionCounts(candidates=0, physically_viable=0, compliant=0, requires_approval=0, ineligible=0)

    missing = missing_fields(c)
    if missing:
        return OptionsResult(**base, outcome="missing_information", missing_fields=missing, counts=empty, reference_fare=None,
                             compliant_options=[], approval_options=[], ineligible_options=[], recommended_flight_ids=[],
                             best_recommended_flight_id=None, best_exception_candidate_id=None,
                             reasons=[Reason(code="missing_required_fields", message=f"Cannot search until these are provided: {', '.join(missing)}.")],
                             filtering_reasons=[])

    candidates = find_candidates(conn, c, now, (existing.flight_id,) if existing else ())
    viable = [f for f, fails in candidates if not fails]
    blocked = [(f, fails) for f, fails in candidates if fails]
    ref = _reference(viable, policy)
    ctx = PolicyContext(now=now, mode=mode, reference_cents=ref.price_cents if ref else None,
                        reference_flight_id=ref.flight_id if ref else None, reference_basis=ref.basis if ref else None,
                        existing_booked_cents=existing.booked_price_cents if existing else None)

    compliant, approval, ineligible = [], [], []
    for f in viable:
        cents = to_cents(f["price"])
        results = evaluate_policies(f, cents, ctx, policy)
        failed = [r for r in results if r.result == "failed"]
        cls = "ineligible" if any(r.non_overridable for r in failed) else "requires_approval" if failed else "compliant"
        matched, missed = _preferences(f, c)
        ev = FlightEvaluation(
            flight=f, classification=cls, price_cents=cents,
            rebooking_increase_cents=(cents - existing.booked_price_cents) if existing else None,
            hard_constraint_failures=[], policy_results=results, violated_rule_ids=[r.rule_id for r in failed],
            requires_manager_approval=cls == "requires_approval",
            exception_total_cents=sum(r.exception_amount_cents for r in failed),
            preferences_matched=matched, preferences_missed=missed)
        {"compliant": compliant, "requires_approval": approval, "ineligible": ineligible}[cls].append(ev)

    # Ranking (stable; final tiebreaker is flight id).
    def dur(e): return e.flight.duration_minutes
    def arr(e): return parse_dt(e.flight.arrival_time)
    compliant.sort(key=lambda e: (len(e.preferences_missed), e.price_cents, dur(e), arr(e), e.flight.id))
    approval.sort(key=lambda e: (len(e.violated_rule_ids), e.exception_total_cents, len(e.preferences_missed),
                                 e.price_cents, dur(e), arr(e), e.flight.id))
    for group in (compliant, approval):
        for i, e in enumerate(group, 1):
            e.rank = i
    for f, fails in blocked:  # hard-constraint ineligible flights
        cents = to_cents(f["price"])
        ineligible.append(FlightEvaluation(flight=f, classification="ineligible", price_cents=cents, hard_constraint_failures=fails,
                                           policy_results=[], violated_rule_ids=[], requires_manager_approval=False))
    ineligible.sort(key=lambda e: e.flight.id)

    filtering = _group_reasons(blocked)
    if compliant:
        outcome, rec = "compliant_options_available", compliant
        reasons = [Reason(code="compliant_options_available", flight_ids=[e.flight.id for e in compliant],
                          message=f"{len(compliant)} flight(s) satisfy all applicable policies; {len(approval)} more would need manager approval.")]
    elif approval:
        outcome, rec = "policy_exception_required", approval
        best = approval[0]
        why = [r for r in best.policy_results if r.result == "failed"]
        reasons = [Reason(code="no_compliant_flights", flight_ids=[e.flight.id for e in approval],
                          message=f"No physically viable flight satisfies every policy; {len(approval)} viable flight(s) need manager approval.")]
        reasons += [Reason(code=f"best_candidate_requires:{r.rule_id}", flight_ids=[best.flight.id], message=r.explanation) for r in why]
    else:
        outcome, rec = "no_viable_flights", []
        if not candidates:
            reasons = [Reason(code="no_flights_on_route_and_date", message=f"No flights exist from {c.origin} to {c.destination} on {c.departure_date}.")]
        elif ineligible and viable:
            reasons = [Reason(code="blocked_by_non_overridable_policy", flight_ids=[e.flight.id for e in ineligible if e.policy_results],
                              message="Every physically viable flight violates a non-overridable policy; manager approval cannot change this.")]
        else:
            reasons = [Reason(code="no_physically_viable_flights", flight_ids=[f["id"] for f, _ in blocked],
                              message="Every flight on this route/date fails a mandatory constraint (availability, status, departure, or traveler requirements); manager approval cannot help.")] + filtering

    return OptionsResult(
        **base, outcome=outcome, missing_fields=[],
        counts=OptionCounts(candidates=len(candidates), physically_viable=len(viable), compliant=len(compliant),
                            requires_approval=len(approval), ineligible=len(ineligible)),
        reference_fare=ref, compliant_options=compliant, approval_options=approval, ineligible_options=ineligible,
        recommended_flight_ids=[e.flight.id for e in rec[:MAX_RECOMMENDED]],
        best_recommended_flight_id=compliant[0].flight.id if compliant else None,
        best_exception_candidate_id=approval[0].flight.id if approval else None,
        reasons=reasons, filtering_reasons=filtering)


def evaluate_trip_options(conn: sqlite3.Connection, trip_id: int, *, mode: str | None = None, **kw) -> OptionsResult | None:
    """mode=None picks disruption_replacement while the trip has an open disruption recovery, else new_booking."""
    trip = queries.get_trip(conn, trip_id)
    if not trip:
        return None
    if mode is None:
        mode = "disruption_replacement" if fetch_one(conn, "SELECT id FROM recoveries WHERE trip_id = ? AND status = 'open'", (trip_id,)) else "new_booking"
    b = fetch_one(conn, "SELECT * FROM bookings WHERE trip_id = ? AND status = 'confirmed'", (trip_id,))
    return evaluate_options(conn, trip_constraints(trip), mode=mode, existing_booking=b,
                            trip_id=trip_id, trip_revision=trip["revision"], **kw)
