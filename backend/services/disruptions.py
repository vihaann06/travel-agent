"""Proactive flight-disruption handling (simulated provider events).

handle_flight_disruption(event) is what a real provider webhook would call. It is idempotent on event_id and:
  1. updates the flight (cancelled, or delayed with departure/arrival shifted by the same minutes, offsets preserved)
  2. finds every confirmed reservation on the flight and decides, deterministically, the impact on each traveler
  3. voids stale proposals / pending approvals that referenced a flight that is no longer viable
  4. for each affected traveler either records a schedule update, or opens a recovery case, evaluates replacements
     (disruption_replacement mode, existing search/policy/ranking services), persists the proposal, and queues a proactive email
  5. the LLM composes every email from the verified context; the backend never books a replacement on its own
Replies are then handled by the normal email workflow, which sees the open recovery case.
"""
import json
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from ..database import execute, fetch_all, fetch_one, get_db, record_event
from . import llm, queries
from . import workflow as wf
from .airports import fmt_local, parse_dt
from .flight_search import flight_violations, trip_constraints
from .options import evaluate_trip_options


class DisruptionEvent(BaseModel):
    event_id: str = Field(min_length=1)
    flight_id: int
    type: Literal["cancellation", "delay"]
    occurred_at: str | None = None
    delay_minutes: int | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.type == "delay" and (self.delay_minutes is None or self.delay_minutes <= 0):
            raise ValueError("delay events need delay_minutes > 0")
        return self


class AffectedTrip(BaseModel):
    trip_id: int
    thread_id: int
    employee_name: str
    booking_id: int
    impact: str                      # cancelled | delay_violates_constraints | delay_ok | already_in_recovery
    action: str | None = None        # the email action chosen
    recovery_id: int | None = None
    communication_id: int | None = None
    notified: bool = False
    error: str | None = None


class DisruptionResult(BaseModel):
    event_id: str
    duplicate: bool = False
    flight_id: int
    flight_number: str
    type: str
    flight_status: str
    new_departure: str | None = None
    new_arrival: str | None = None
    affected_count: int = 0
    notified_count: int = 0
    failed_notifications: int = 0
    recoveries_started: int = 0
    schedule_updates: int = 0
    proposals_invalidated: int = 0
    approvals_invalidated: int = 0
    affected_trips: list[AffectedTrip] = []


def _iso(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _shift(iso: str, minutes: int) -> str:
    return (datetime.fromisoformat(iso) + timedelta(minutes=minutes)).isoformat()  # fixed offset is preserved


def _snapshot(f: dict) -> dict:
    return {"status": f["status"], "departure_time": f["departure_time"], "arrival_time": f["arrival_time"]}


def _caused_violations(flight_before: dict, flight_after: dict, constraints, now) -> list:
    """Mandatory requirements the disruption newly breaks (a trip that already violated something is not blamed on the delay)."""
    before = {c.code for c in flight_violations(flight_before, constraints, now)}
    return [c for c in flight_violations(flight_after, constraints, now) if c.code not in before]


def _recovery_decision(conn, trip_id: int, base: dict, now: datetime) -> wf.Decision:
    result = evaluate_trip_options(conn, trip_id, now=now)  # open recovery => disruption_replacement mode, original flight excluded
    trip = queries.get_trip(conn, trip_id)
    common = base | {"outcome": result.outcome, "mode": result.mode,
                     "reference_fare": result.reference_fare.explanation if result.reference_fare else None}
    if result.compliant_options:
        views = wf._propose(conn, trip, result.compliant_options[:3], now)
        return wf.Decision("disruption_replacement_options", common | {
            "options": views, "required_next_action": "Reply with the option you want booked (for example 'Please book option 1'), or tell us if you would prefer to change your requirements. Nothing has been booked yet."})
    if result.approval_options:
        views = wf._propose(conn, trip, result.approval_options[:3], now)
        return wf.Decision("disruption_exception_options", common | {
            "options": views, "best_exception_option_number": 1, "why_no_compliant_option": [r.message for r in result.reasons],
            "required_next_action": "No option fully satisfies company policy. If the employee wants one, they must authorize it explicitly (for example 'Please book option 1'); only then will manager approval be requested. Nothing has been booked or requested yet."})
    return wf.Decision("disruption_no_alternatives", common | {
        "reasons": [r.message for r in result.reasons + result.filtering_reasons],
        "required_next_action": "Ask whether the employee can adjust their requirements (date, arrival deadline, times, airlines) so alternatives can be searched again. The cancelled/disrupted reservation has not been replaced."})


def handle_flight_disruption(event: DisruptionEvent | dict, now: datetime | None = None) -> DisruptionResult:
    event = event if isinstance(event, DisruptionEvent) else DisruptionEvent(**event)
    now = now or wf.clock()

    # ---- idempotency + preconditions (read-only)
    with get_db() as conn:
        prior = fetch_one(conn, "SELECT result_json, flight_id FROM disruptions WHERE event_id = ?", (event.event_id,))
        if prior:
            f = queries.get_flight(conn, prior["flight_id"])
            res = DisruptionResult(**json.loads(prior["result_json"])) if prior["result_json"] else DisruptionResult(
                event_id=event.event_id, flight_id=f["id"], flight_number=f["flight_number"], type=event.type, flight_status=f["status"])
            res.duplicate = True
            return res
        flight = queries.get_flight(conn, event.flight_id)
        if not flight:
            raise wf.WorkflowError(f"Flight {event.flight_id} not found.", 404)
        if flight["status"] == "cancelled" and event.type == "delay":
            raise wf.WorkflowError("A cancelled flight cannot be delayed.", 409)
        has_travelers = fetch_one(conn, "SELECT 1 FROM bookings WHERE flight_id = ? AND status = 'confirmed'", (event.flight_id,))
    if has_travelers:
        llm.ensure_configured()  # fail before changing anything if proactive emails cannot be composed

    # ---- phase 1: apply the event, decide impacts, open recoveries, queue emails (one atomic transaction)
    queued: list[tuple[AffectedTrip, int]] = []
    with get_db(immediate=True) as conn:
        if fetch_one(conn, "SELECT id FROM disruptions WHERE event_id = ?", (event.event_id,)):  # lost a race with an identical event
            return handle_flight_disruption(event, now)
        before = queries.get_flight(conn, event.flight_id)
        if event.type == "cancellation":
            conn.execute("UPDATE flights SET status = 'cancelled' WHERE id = ?", (event.flight_id,))
        else:
            conn.execute("UPDATE flights SET status = 'delayed', departure_time = ?, arrival_time = ? WHERE id = ?",
                         (_shift(before["departure_time"], event.delay_minutes), _shift(before["arrival_time"], event.delay_minutes), event.flight_id))
        after = queries.get_flight(conn, event.flight_id)
        disruption_id = execute(conn, "INSERT INTO disruptions (event_id, flight_id, type, delay_minutes, occurred_at, received_at, before_json, after_json) "
                                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (event.event_id, event.flight_id, event.type, event.delay_minutes, event.occurred_at or _iso(now), _iso(now),
                                 json.dumps(_snapshot(before)), json.dumps(_snapshot(after))))
        result = DisruptionResult(event_id=event.event_id, flight_id=after["id"], flight_number=after["flight_number"], type=event.type,
                                  flight_status=after["status"], new_departure=after["departure_time"], new_arrival=after["arrival_time"])
        record_event(conn, "flight.disruption", {"event_id": event.event_id, "flight_id": after["id"], "flight_number": after["flight_number"],
                                                 "type": event.type, "delay_minutes": event.delay_minutes, "before": _snapshot(before),
                                                 "after": _snapshot(after)}, _iso(now))

        # stale proposals / pending approvals on flights that are no longer viable (non-booked trips included)
        for ap in fetch_all(conn, "SELECT a.id, a.trip_id FROM approvals a WHERE a.flight_id = ? AND a.status = 'pending'", (event.flight_id,)):
            c = trip_constraints(queries.get_trip(conn, ap["trip_id"]))
            if event.type == "cancellation" or _caused_violations(before, after, c, now):
                conn.execute("UPDATE approvals SET status = 'invalidated', invalidated_reason = 'flight_disrupted', decided_at = ? WHERE id = ?", (_iso(now), ap["id"]))
                record_event(conn, "approval.invalidated", {"trip_id": ap["trip_id"], "approval_id": ap["id"], "reason": "flight_disrupted",
                                                            "event_id": event.event_id}, _iso(now))
                result.approvals_invalidated += 1
        for pr in fetch_all(conn, "SELECT id, trip_id, flight_ids_json FROM proposals WHERE invalidated_reason IS NULL"):
            if event.flight_id not in json.loads(pr["flight_ids_json"]):
                continue
            c = trip_constraints(queries.get_trip(conn, pr["trip_id"]))
            if event.type == "cancellation" or _caused_violations(before, after, c, now):
                conn.execute("UPDATE proposals SET invalidated_reason = 'flight_disrupted' WHERE id = ?", (pr["id"],))
                record_event(conn, "proposal.invalidated", {"trip_id": pr["trip_id"], "proposal_id": pr["id"], "reason": "flight_disrupted",
                                                            "event_id": event.event_id}, _iso(now))
                result.proposals_invalidated += 1

        # affected travelers: confirmed reservations on this flight
        for b in fetch_all(conn, "SELECT * FROM bookings WHERE flight_id = ? AND status = 'confirmed' ORDER BY id", (event.flight_id,)):
            trip = queries.get_trip(conn, b["trip_id"])
            thread = fetch_one(conn, "SELECT * FROM threads WHERE trip_id = ?", (trip["id"],))
            emp = queries.get_employee(conn, trip["employee_id"])
            violations = [] if event.type == "cancellation" else _caused_violations(before, after, trip_constraints(trip), now)
            impact = "cancelled" if event.type == "cancellation" else "delay_violates_constraints" if violations else "delay_ok"
            at = AffectedTrip(trip_id=trip["id"], thread_id=thread["id"], employee_name=emp["name"], booking_id=b["id"], impact=impact)
            result.affected_trips.append(at)
            if impact != "delay_ok" and fetch_one(conn, "SELECT id FROM recoveries WHERE booking_id = ? AND status = 'open'", (b["id"],)):
                at.impact, at.action = "already_in_recovery", "none"   # a recovery conversation is already running for this reservation
                continue
            if impact == "delay_ok":
                info = {"event_type": "delay", "delay_minutes": event.delay_minutes, "original_flight": wf.flight_view(after),
                        "flight_operational_status": "delayed", "original_flight_usable": True, "impact_on_traveler": "none: all mandatory requirements still met",
                        "previous_departure": fmt_local(parse_dt(before["departure_time"])), "previous_arrival": fmt_local(parse_dt(before["arrival_time"])),
                        "new_departure": fmt_local(parse_dt(after["departure_time"])), "new_arrival": fmt_local(parse_dt(after["arrival_time"]))}
                decision = wf.Decision("flight_delay_schedule_update", {"disruption": info, "booking_id": b["id"],
                                       "required_next_action": "No action needed unless the new times no longer work; the reservation remains booked."})
                result.schedule_updates += 1
            else:
                rec_id = execute(conn, "INSERT INTO recoveries (disruption_id, trip_id, booking_id, flight_id, impact, status, created_at) "
                                       "VALUES (?, ?, ?, ?, ?, 'open', ?)", (disruption_id, trip["id"], b["id"], event.flight_id, impact, _iso(now)))
                at.recovery_id = rec_id
                result.recoveries_started += 1
                info = wf.disruption_info(conn, fetch_one(conn, "SELECT * FROM recoveries WHERE id = ?", (rec_id,)))
                if violations:
                    info["requirement_violations"] = [v.explanation for v in violations]
                decision = _recovery_decision(conn, trip["id"], {"disruption": info}, now)
            at.action = decision.action
            record_event(conn, "disruption.detected", {"trip_id": trip["id"], "thread_id": thread["id"], "event_id": event.event_id,
                                                       "flight_id": event.flight_id, "booking_id": b["id"], "impact": impact, "type": event.type,
                                                       "delay_minutes": event.delay_minutes, "recovery_id": at.recovery_id}, _iso(now))
            record_event(conn, "agent.decision", {"trip_id": trip["id"], "thread_id": thread["id"], "action": decision.action, "proactive": True,
                                                  "outcome": decision.extras.get("outcome"),
                                                  "option_flight_ids": [o["flight_id"] for o in decision.extras.get("options", [])]}, _iso(now))
            ectx = wf._context(conn, decision.action, thread, emp, "employee", trip["id"], decision.extras, now)
            comm_id = wf._queue(conn, "employee_reply", emp, thread, trip["id"], None, ectx, now)
            at.communication_id = comm_id
            queued.append((at, comm_id))
        result.affected_count = len(result.affected_trips)

    # ---- phase 2: compose + deliver (state is committed; failures are recorded per traveler and are retryable)
    for at, comm_id in queued:
        try:
            wf._deliver(comm_id, now)
            at.notified = True
        except (llm.LLMError, llm.LLMConfigError) as e:
            at.error = str(e)
    result.notified_count = sum(1 for a in result.affected_trips if a.notified)
    result.failed_notifications = sum(1 for a in result.affected_trips if a.error)
    with get_db() as conn:
        conn.execute("UPDATE disruptions SET result_json = ? WHERE event_id = ?", (result.model_dump_json(), event.event_id))
    return result
