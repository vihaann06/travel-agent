"""Deterministic company-policy engine. All money is integer cents.

Each rule is configured in the policy JSON (`enforcement`: "approval" | "non_overridable").
A failed approval rule => manager approval needed; a failed non_overridable rule => ineligible.
"""
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..database import ROOT
from ..models import PolicyResult
from .airports import fmt_local, hm, is_domestic, usd


def load_policy() -> dict:
    path = Path(os.environ.get("POLICY_PATH", ROOT / "data" / "seed" / "policy.json"))
    return json.loads(path.read_text())


def to_cents(price) -> int:
    from decimal import ROUND_HALF_UP, Decimal
    return int((Decimal(str(price)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@dataclass
class PolicyContext:
    now: datetime
    mode: str = "new_booking"                 # or "disruption_replacement"
    reference_cents: int | None = None        # cheapest viable cabin-compliant fare (or fallback)
    reference_flight_id: int | None = None
    reference_basis: str | None = None
    existing_booked_cents: int | None = None  # fare of the reservation being replaced, if any


def _r(result, explanation, threshold=None, actual=None, unit=None, exception=0):
    return dict(result=result, explanation=explanation, threshold=threshold, actual=actual, unit=unit,
                exception_amount_cents=exception)


def _absolute_cap(f, price, ctx, p):
    domestic = is_domestic(f["origin"], f["destination"])
    cap = p["domestic_cap_cents"] if domestic else p["international_cap_cents"]
    kind = "domestic" if domestic else "international"
    if price > cap:
        return _r("failed", f"Fare {usd(price)} exceeds the {kind} fare cap of {usd(cap)}.", cap, price, "cents", price - cap)
    return _r("passed", f"Fare {usd(price)} is within the {kind} fare cap of {usd(cap)}.", cap, price, "cents")


def _relative_fare(f, price, ctx, p):
    if ctx.reference_cents is None:
        return _r("not_applicable", "No reference fare is available.", unit="cents")
    limit = ctx.reference_cents * p["max_percent_of_cheapest"] // 100
    note = ""
    if ctx.reference_basis == "cheapest_viable_fallback":
        note = " (no cabin-compliant flight is viable, so the reference is the cheapest physically viable flight)"
    ref = f"reference fare {usd(ctx.reference_cents)}{note}"
    pct = p["max_percent_of_cheapest"]
    if price > limit:
        return _r("failed", f"Fare {usd(price)} exceeds {pct}% of the {ref}, i.e. {usd(limit)}.", limit, price, "cents", price - limit)
    return _r("passed", f"Fare {usd(price)} is within {pct}% of the {ref}, i.e. {usd(limit)}.", limit, price, "cents")


def _cabin_class(f, price, ctx, p):
    limit, required = p["max_duration_minutes_exclusive"], p["required_cabin"]
    d = f["duration_minutes"]
    if d >= limit:
        return _r("not_applicable", f"Flight duration {hm(d)} is {hm(limit)} or longer, so the {required}-only rule does not apply.", limit, d, "minutes")
    if f["cabin"] != required:
        return _r("failed", f"Flight duration {hm(d)} is under {hm(limit)}, which requires {required}; this fare is {f['cabin']}.", required, f["cabin"], "cabin")
    return _r("passed", f"Flight duration {hm(d)} is under {hm(limit)} and the cabin is {required}.", required, f["cabin"], "cabin")


def _advance_booking(f, price, ctx, p):
    min_days = p["min_days_before_departure"]
    if ctx.mode != "new_booking":
        return _r("not_applicable", "Advance-booking rule does not apply to involuntary disruption replacements.", min_days, None, "days")
    from .airports import parse_dt
    lead = parse_dt(f["departure_time"]) - ctx.now
    days = round(lead.total_seconds() / 86400, 2)
    if lead < timedelta(days=min_days):
        return _r("failed", f"Booked {days} days before departure ({fmt_local(parse_dt(f['departure_time']))}); at least {min_days} days required.", min_days, days, "days")
    return _r("passed", f"Booked {days} days before departure; at least {min_days} days required.", min_days, days, "days")


def _rebooking_cost(f, price, ctx, p):
    if ctx.existing_booked_cents is None:
        return _r("not_applicable", "There is no existing reservation to replace.", p["max_increase_cents"], None, "cents")
    inc, mx = price - ctx.existing_booked_cents, p["max_increase_cents"]
    sign = "above" if inc >= 0 else "below"
    base = f"Replacement fare {usd(price)} is {usd(abs(inc))} {sign} the original fare of {usd(ctx.existing_booked_cents)}"
    if inc > mx:
        return _r("failed", f"{base}; increases over {usd(mx)} need approval.", mx, inc, "cents", inc - mx)
    return _r("passed", f"{base}; the maximum allowed increase is {usd(mx)}.", mx, inc, "cents")


RULES = {
    "absolute_fare_cap": _absolute_cap,
    "price_premium_approval": _relative_fare,
    "short_haul_economy": _cabin_class,
    "advance_booking_approval": _advance_booking,
    "rebooking_cost_approval": _rebooking_cost,
}


def evaluate_rule(rule: dict, flight: dict, price_cents: int, ctx: PolicyContext) -> PolicyResult:
    out = RULES[rule["id"]](flight, price_cents, ctx, rule["params"])
    failed = out["result"] == "failed"
    non_overridable = failed and rule.get("enforcement", "approval") == "non_overridable"
    return PolicyResult(rule_id=rule["id"], requires_manager_approval=failed and not non_overridable,
                        non_overridable=non_overridable, **out)


def evaluate_policies(flight: dict, price_cents: int, ctx: PolicyContext, policy: dict) -> list[PolicyResult]:
    return [evaluate_rule(r, flight, price_cents, ctx) for r in policy["rules"] if r["id"] in RULES and r.get("enabled", True)]


def cabin_compliant(flight: dict, policy: dict) -> bool:
    """True unless the cabin-class rule fails (used for the reference fare)."""
    for r in policy["rules"]:
        if r["id"] == "short_haul_economy" and r.get("enabled", True):
            return _cabin_class(flight, 0, None, r["params"])["result"] != "failed"
    return True
