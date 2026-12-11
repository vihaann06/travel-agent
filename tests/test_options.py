"""Sprint 2: deterministic search, policy evaluation, ranking and the /options endpoint."""
import copy
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend.database import connect, execute
from backend.models import TripConstraints
from backend.seed import demo_now, seed
from backend.services.flight_search import find_candidates, search_viable_flights
from backend.services.options import evaluate_options, evaluate_trip_options
from backend.services.policy import load_policy

NOW = demo_now()


def day(n: int) -> str:
    return (NOW.date() + timedelta(days=n)).isoformat()


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "t.db"))
    seed()
    c = connect()
    yield c
    c.close()


def tc(**kw) -> TripConstraints:
    base = dict(origin="BOS", destination="ORD", departure_date=day(8))
    return TripConstraints(**{**base, **kw})


def by_id(result, fid):
    for group in (result.compliant_options, result.approval_options, result.ineligible_options):
        for e in group:
            if e.flight.id == fid:
                return e
    raise AssertionError(f"flight {fid} not evaluated")


def rule(ev, rule_id):
    return next(r for r in ev.policy_results if r.rule_id == rule_id)


# ---- search / hard constraints

def test_route_and_date_filtering(conn):
    ids = {f["id"] for f in search_viable_flights(conn, tc(origin="BOS", destination="SFO", departure_date=day(10)), NOW)}
    assert ids == {1, 2, 3, 4, 5, 6}  # excludes sold-out 7, cancelled 25, and all D+11 flights
    assert not find_candidates(conn, tc(destination="LHR"), NOW)


def test_arrival_deadline_overnight_and_timezones(conn):
    c = dict(origin="JFK", destination="LHR", departure_date=day(15))
    # Overnight: depart Dec 22 evening, arrive Dec 23. Only BA 178 (06:05 GMT) beats 06:30 GMT.
    ids = {f["id"] for f in search_viable_flights(conn, tc(**c, arrival_before=f"{day(16)}T06:30:00+00:00"), NOW)}
    assert ids == {21}
    sfo = dict(origin="BOS", destination="SFO", departure_date=day(10))
    # AA 177 lands 17:15 PST (= 20:15 EST). Same instant expressed in different zones behaves the same.
    assert 4 in {f["id"] for f in search_viable_flights(conn, tc(**sfo, arrival_before=f"{day(10)}T17:15:00-08:00"), NOW)}
    assert 4 not in {f["id"] for f in search_viable_flights(conn, tc(**sfo, arrival_before=f"{day(10)}T20:00:00-05:00"), NOW)}
    assert 4 in {f["id"] for f in search_viable_flights(conn, tc(**sfo, arrival_before=f"{day(10)}T20:30:00-05:00"), NOW)}
    # Offset-less deadlines are read in the destination's timezone (PST).
    assert 4 not in {f["id"] for f in search_viable_flights(conn, tc(**sfo, arrival_before=f"{day(10)}T17:00:00"), NOW)}


def test_soldout_cancelled_departed_excluded(conn):
    r = evaluate_options(conn, tc(origin="BOS", destination="SFO", departure_date=day(10)))
    codes = {c.code for fid in (7, 25) for c in by_id(r, fid).hard_constraint_failures}
    assert codes == {"sold_out", "cancelled"}
    r = evaluate_options(conn, tc(departure_date=day(0)))
    assert [c.code for c in by_id(r, 26).hard_constraint_failures] == ["already_departed"]
    assert by_id(r, 27).classification != "ineligible"


def test_hard_traveler_constraint(conn):
    r = evaluate_options(conn, tc(hard={"airlines_excluded": ["United"], "latest_departure": "10:00"}))
    assert {c.code for c in by_id(r, 11).hard_constraint_failures} == {"airline_excluded"}
    assert {c.code for c in by_id(r, 13).hard_constraint_failures} == {"departs_after_latest"}
    assert by_id(r, 12).classification != "ineligible"


# ---- policy rules

def test_fare_caps_domestic_and_international(conn):
    dom = evaluate_options(conn, tc(origin="BOS", destination="SFO", departure_date=day(10)))
    r = rule(by_id(dom, 5), "absolute_fare_cap")
    assert (r.result, r.threshold, r.actual, r.requires_manager_approval) == ("failed", 50000, 138000, True)
    assert rule(by_id(dom, 4), "absolute_fare_cap").result == "passed"
    intl = evaluate_options(conn, tc(origin="JFK", destination="LHR", departure_date=day(15)))
    assert rule(by_id(intl, 21), "absolute_fare_cap").threshold == 120000
    assert rule(by_id(intl, 21), "absolute_fare_cap").result == "failed"
    assert rule(by_id(intl, 22), "absolute_fare_cap").result == "passed"  # $584 is fine under the $1,200 cap


def test_cabin_rule_short_haul_requires_approval(conn):
    r = evaluate_options(conn, tc())
    cab = rule(by_id(r, 14), "short_haul_economy")
    assert cab.result == "failed" and cab.requires_manager_approval
    assert rule(by_id(r, 11), "short_haul_economy").result == "passed"
    long = evaluate_options(conn, tc(origin="BOS", destination="SFO", departure_date=day(10)))
    assert rule(by_id(long, 5), "short_haul_economy").result == "not_applicable"  # business, but 6h25m


def test_relative_price_threshold(conn):
    r = evaluate_options(conn, tc())  # reference = $164 -> limit $196.80 -> floor 19680 cents
    assert r.reference_fare.price_cents == 16400 and r.reference_fare.basis == "cheapest_cabin_compliant"
    assert rule(by_id(r, 11), "price_premium_approval").result == "passed"   # $189
    fail = rule(by_id(r, 12), "price_premium_approval")                      # $215
    assert fail.result == "failed" and fail.threshold == 19680 and fail.exception_amount_cents == 21500 - 19680


def test_reference_fare_fallback_when_no_cabin_compliant(conn):
    r = evaluate_options(conn, tc(hard={"earliest_departure": "17:00"}))  # only business AA 1405 remains
    assert r.reference_fare.basis == "cheapest_viable_fallback" and r.reference_fare.price_cents == 64000
    assert "fell back" in r.reference_fare.explanation
    assert "no cabin-compliant" in rule(by_id(r, 14), "price_premium_approval").explanation


def test_short_notice_requires_approval_and_replacement_exempt(conn):
    c = tc(departure_date=day(3))
    new = evaluate_options(conn, c)
    assert new.outcome == "policy_exception_required"
    assert all(rule(e, "advance_booking_approval").result == "failed" for e in new.approval_options)
    repl = evaluate_options(conn, c, mode="disruption_replacement")
    assert all(rule(e, "advance_booking_approval").result == "not_applicable" for e in repl.compliant_options)
    assert repl.outcome == "compliant_options_available"


def test_rebooking_cost(conn):
    r = evaluate_trip_options(conn, 3)  # booked VS 4 at $548
    assert r.existing_booking.booked_price_cents == 54800 and all(e.flight.id != 20 for e in r.compliant_options + r.approval_options)
    assert rule(by_id(r, 22), "rebooking_cost_approval").actual == 3600 and by_id(r, 22).classification == "compliant"
    ev = by_id(r, 24)  # $790: +$242
    rb = rule(ev, "rebooking_cost_approval")
    assert (rb.result, rb.actual, rb.exception_amount_cents) == ("failed", 24200, 4200)
    assert evaluate_options(conn, tc(), mode="new_booking").existing_booking is None
    assert rule(by_id(evaluate_options(conn, tc()), 11), "rebooking_cost_approval").result == "not_applicable"


def test_multiple_simultaneous_exceptions(conn):
    ev = by_id(evaluate_options(conn, tc()), 14)  # business, short-haul, $640
    assert set(ev.violated_rule_ids) == {"absolute_fare_cap", "price_premium_approval", "short_haul_economy"}
    assert ev.classification == "requires_approval" and ev.requires_manager_approval


def test_non_overridable_policy_is_ineligible(conn):
    policy = copy.deepcopy(load_policy())
    next(r for r in policy["rules"] if r["id"] == "short_haul_economy")["enforcement"] = "non_overridable"
    r = evaluate_options(conn, tc(), policy=policy)
    ev = by_id(r, 14)
    assert ev.classification == "ineligible" and not ev.requires_manager_approval
    assert rule(ev, "short_haul_economy").non_overridable
    assert ev.flight.id not in r.recommended_flight_ids and r.best_exception_candidate_id != 14
    # when every viable flight is blocked this way, there is no exception path
    only_biz = evaluate_options(conn, tc(hard={"earliest_departure": "17:00"}), policy=policy)
    assert only_biz.outcome == "no_viable_flights" and only_biz.reasons[0].code == "blocked_by_non_overridable_policy"


# ---- outcomes

def test_incomplete_trip(conn):
    r = evaluate_options(conn, TripConstraints(origin="BOS"))
    assert r.outcome == "missing_information" and r.missing_fields == ["destination", "departure_date"]
    assert r.compliant_options == [] and r.recommended_flight_ids == []


def test_compliant_options_available(conn):
    r = evaluate_options(conn, tc())
    assert r.outcome == "compliant_options_available"
    assert [e.flight.id for e in r.compliant_options] == [13, 11]  # price order: $164, $189
    assert r.best_recommended_flight_id == 13 and r.recommended_flight_ids == [13, 11]
    assert r.counts.compliant == 2 and r.counts.requires_approval == 2
    assert {e.flight.id for e in r.approval_options} == {12, 14}  # kept separately


def test_policy_exception_required(conn):
    r = evaluate_options(conn, tc(departure_date=day(3)))
    assert r.outcome == "policy_exception_required" and r.counts.compliant == 0
    assert r.best_recommended_flight_id is None and r.best_exception_candidate_id == 18  # $388 beats $412
    assert r.recommended_flight_ids == [18, 17]
    assert any(x.code == "best_candidate_requires:advance_booking_approval" for x in r.reasons)


def test_no_viable_flights(conn):
    r = evaluate_options(conn, tc(origin="BOS", destination="SFO", departure_date=day(10), arrival_before=f"{day(10)}T08:00:00-08:00"))
    assert r.outcome == "no_viable_flights" and r.counts.physically_viable == 0
    assert r.best_exception_candidate_id is None and r.approval_options == []
    assert {x.code for x in r.filtering_reasons} >= {"arrives_after_deadline", "sold_out", "cancelled"}
    assert evaluate_options(conn, tc(destination="LHR")).reasons[0].code == "no_flights_on_route_and_date"


def test_soft_preferences_rank_but_never_eliminate(conn):
    r = evaluate_options(conn, tc(soft={"preferred_departure_window": ["07:00", "10:00"]}))
    assert [e.flight.id for e in r.compliant_options] == [11, 13]  # window match beats the cheaper $164 flight
    assert by_id(r, 13).preferences_missed == ["preferred_departure_time"] and by_id(r, 13).classification == "compliant"


def test_ranking_is_deterministic_with_stable_ties(conn):
    for fid, num in ((901, "XX 2"), (900, "XX 1")):  # inserted out of order, identical to AA 1327 on D+9 ($179, 09:30)
        execute(conn, "INSERT INTO flights VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (fid, "Acme Air", num, "BOS", "ORD", f"{day(9)}T09:30:00-05:00", f"{day(9)}T11:15:00-06:00", 165, "economy", 179, 5, "scheduled"))
    conn.commit()
    c = tc(departure_date=day(9))
    a, b = evaluate_options(conn, c), evaluate_options(conn, c)
    assert a.model_dump() == b.model_dump()
    assert [e.flight.id for e in a.compliant_options][:3] == [16, 900, 901]
    assert [e.rank for e in a.compliant_options] == list(range(1, len(a.compliant_options) + 1))


# ---- API

def test_options_endpoint_and_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "api.db"))
    from backend.main import app

    def counts():
        c = connect()
        try:
            return [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("trips", "messages", "bookings", "approvals", "events")]
        finally:
            c.close()

    with TestClient(app) as client:
        before = counts()
        outcomes = {t: client.get(f"/api/trips/{t}/options").json() for t in range(1, 7)}
        assert counts() == before
        assert [outcomes[t]["outcome"] for t in range(1, 7)] == [
            "missing_information", "compliant_options_available", "compliant_options_available",
            "policy_exception_required", "compliant_options_available", "no_viable_flights"]
        assert outcomes[1]["missing_fields"] == ["origin", "destination", "departure_date"]
        assert outcomes[2]["trip_revision"] == 1 and outcomes[2]["best_recommended_flight_id"] == 4
        assert outcomes[4]["best_exception_candidate_id"] == 18
        assert client.get("/api/trips/999/options").status_code == 404
        assert client.get("/api/trips/4/options", params={"mode": "disruption_replacement"}).json()["outcome"] == "compliant_options_available"
