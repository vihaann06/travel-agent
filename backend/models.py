"""Pydantic response models for the read-only API."""
from typing import Any, Literal

from pydantic import BaseModel

Cabin = Literal["economy", "premium_economy", "business", "first"]
TripStatus = Literal["draft", "options_proposed", "awaiting_approval", "booked", "cancelled"]


class Health(BaseModel):
    status: Literal["ok"]
    llm_configured: bool = False


class Employee(BaseModel):
    id: int
    name: str
    email: str
    manager_id: int | None


class Flight(BaseModel):
    id: int
    airline: str
    flight_number: str
    origin: str
    destination: str
    departure_time: str  # origin-local ISO-8601 with offset
    arrival_time: str    # destination-local ISO-8601 with offset
    duration_minutes: int
    cabin: Cabin
    price: float
    available_seats: int
    status: Literal["scheduled", "delayed", "cancelled"]


class Message(BaseModel):
    id: int
    thread_id: int
    sender: str
    recipient: str
    body: str
    direction: Literal["inbound", "outbound"]
    created_at: str
    subject: str | None = None


class Booking(BaseModel):
    id: int
    trip_id: int
    flight_id: int
    booked_price: float
    status: Literal["confirmed", "replaced", "cancelled"]
    created_at: str
    flight: Flight | None = None
    replaces_booking_id: int | None = None
    replaced_by_booking_id: int | None = None
    closed_at: str | None = None
    change: dict[str, Any] | None = None  # replacement audit (original/new flight + fare, incremental cost)


class Approval(BaseModel):
    id: int
    trip_id: int
    trip_revision: int
    flight_id: int
    approver_id: int
    status: Literal["pending", "approved", "rejected", "invalidated"]
    reason: str | None
    created_at: str
    kind: Literal["new_booking", "replacement"] = "new_booking"
    replaces_booking_id: int | None = None
    approved_price_cents: int | None = None
    manager_email_status: Literal["pending", "queued", "failed"] = "queued"
    decided_at: str | None = None
    decided_by: str | None = None
    invalidated_reason: str | None = None
    executed_booking_id: int | None = None


class Recovery(BaseModel):
    id: int
    disruption_id: int
    trip_id: int
    booking_id: int
    flight_id: int
    impact: Literal["cancelled", "delay_violates_constraints"]
    status: Literal["open", "resolved", "closed"]
    resolution: str | None = None
    resolution_booking_id: int | None = None
    created_at: str
    closed_at: str | None = None
    event_type: str | None = None
    delay_minutes: int | None = None


class ManagerEmail(BaseModel):
    subject: str
    body: str
    created_at: str


class ApprovalDetail(Approval):
    flight: Flight | None = None
    approver_name: str
    approver_email: str
    exceptions: list[dict[str, Any]] = []   # snapshot: [{rule_id, exception_amount_cents, explanation}]
    employee_authorized: bool = False
    original_price_cents: int | None = None
    incremental_cost_cents: int | None = None
    manager_email: ManagerEmail | None = None


class Trip(BaseModel):
    id: int
    employee_id: int
    origin: str | None
    destination: str | None
    departure_date: str | None
    arrival_before: str | None
    cabin_preference: Cabin | None
    preferences: dict[str, Any]
    status: TripStatus
    revision: int
    created_at: str
    updated_at: str


class TripDetail(Trip):
    thread_id: int | None
    employee: Employee
    manager: Employee | None
    booking: Booking | None           # the currently confirmed reservation, if any
    bookings: list[Booking] = []      # full history: confirmed, replaced, cancelled
    recoveries: list[Recovery] = []   # flight-disruption cases for this trip
    approvals: list[ApprovalDetail]


class GmailStatus(BaseModel):
    enabled: bool
    state: Literal["disabled", "misconfigured", "not_authenticated", "connecting", "connected", "error"]
    agent_email: str
    employees: list[str] = []            # masked allowlisted traveler addresses
    manager_email: str | None = None     # masked
    poll_interval_seconds: float
    last_poll_at: str | None = None
    last_error: str | None = None
    problems: list[str] = []
    linked_threads: int = 0
    inbound_failed: int = 0
    deliveries_failed: int = 0
    deliveries_sent: int = 0


class ThreadSummary(BaseModel):
    id: int
    subject: str
    employee_id: int
    employee_name: str
    trip_id: int | None
    trip_status: TripStatus | None
    latest_message_preview: str | None
    latest_message_at: str | None
    disrupted: bool = False   # an open flight-disruption recovery exists
    source: Literal["gmail", "simulated"] = "simulated"   # gmail = linked to a real Gmail conversation


class ThreadDetail(BaseModel):
    id: int
    subject: str
    created_at: str
    employee: Employee
    messages: list[Message]
    trip: TripDetail | None


class PolicyRule(BaseModel):
    id: str
    description: str
    enforcement: Literal["approval", "non_overridable"] = "approval"
    params: dict[str, Any]


class Policy(BaseModel):
    version: int
    currency: str
    enforced: bool
    rules: list[PolicyRule]


# ---------------------------------------------------------------- Sprint 2: search / policy / ranking

SearchOutcome = Literal["compliant_options_available", "policy_exception_required", "no_viable_flights", "missing_information"]
BookingMode = Literal["new_booking", "disruption_replacement"]
Classification = Literal["compliant", "requires_approval", "ineligible"]


class TripConstraints(BaseModel):
    """Structured constraints the search runs on. `hard` = traveler-mandatory, `soft` = ranking-only preferences.

    hard keys: earliest_departure/latest_departure ("HH:MM" origin-local), airlines_allowed, airlines_excluded, required_cabin
    soft keys: preferred_airlines, preferred_departure_window ["HH:MM","HH:MM"], preferred_cabin
    """
    origin: str | None = None
    destination: str | None = None
    departure_date: str | None = None   # origin-local YYYY-MM-DD
    arrival_before: str | None = None   # ISO-8601; offset-less values are read in the destination's timezone
    cabin_preference: Cabin | None = None  # soft
    hard: dict[str, Any] = {}
    soft: dict[str, Any] = {}


class ConstraintCheck(BaseModel):
    """A failed hard constraint (the flight cannot be booked, even with manager approval)."""
    code: str
    explanation: str
    threshold: Any = None
    actual: Any = None


class PolicyResult(BaseModel):
    rule_id: str
    result: Literal["passed", "failed", "not_applicable"]
    explanation: str
    threshold: Any = None
    actual: Any = None
    unit: str | None = None  # cents | minutes | days | cabin
    requires_manager_approval: bool
    non_overridable: bool
    exception_amount_cents: int = 0  # financial size of the violation (0 if non-financial)


class FlightEvaluation(BaseModel):
    flight: Flight
    classification: Classification
    price_cents: int
    rebooking_increase_cents: int | None = None
    hard_constraint_failures: list[ConstraintCheck]
    policy_results: list[PolicyResult]
    violated_rule_ids: list[str]
    requires_manager_approval: bool
    exception_total_cents: int = 0
    preferences_matched: list[str] = []
    preferences_missed: list[str] = []
    rank: int | None = None  # 1-based within its group


class ReferenceFare(BaseModel):
    price_cents: int
    flight_id: int
    basis: Literal["cheapest_cabin_compliant", "cheapest_viable_fallback"]
    explanation: str


class Reason(BaseModel):
    code: str
    message: str
    flight_ids: list[int] = []


class OptionCounts(BaseModel):
    candidates: int            # flights on the route and local departure date
    physically_viable: int     # pass every hard constraint
    compliant: int
    requires_approval: int
    ineligible: int            # failed a hard constraint or a non-overridable policy


class ExistingBooking(BaseModel):
    booking_id: int
    flight_id: int
    booked_price_cents: int


class OptionsResult(BaseModel):
    trip_id: int | None = None
    trip_revision: int | None = None
    mode: BookingMode
    evaluated_at: str  # demo clock, UTC
    constraints: TripConstraints
    existing_booking: ExistingBooking | None = None
    outcome: SearchOutcome
    missing_fields: list[str]
    counts: OptionCounts
    reference_fare: ReferenceFare | None
    compliant_options: list[FlightEvaluation]
    approval_options: list[FlightEvaluation]
    ineligible_options: list[FlightEvaluation]
    recommended_flight_ids: list[int]          # up to 3: best compliant, else best approval-required
    best_recommended_flight_id: int | None     # best compliant flight
    best_exception_candidate_id: int | None    # best approval-required flight, when any exist
    reasons: list[Reason]                      # why this outcome
    filtering_reasons: list[Reason]            # why flights on the route/date were excluded


class EventOut(BaseModel):
    id: int
    event_type: str
    created_at: str
    payload: dict[str, Any]


class CommunicationOut(BaseModel):
    id: int
    kind: str
    status: Literal["pending", "sent", "failed"]
    error: str | None
    recipient: str
    approval_id: int | None
    created_at: str
    sent_at: str | None


class FlightOps(Flight):
    active_reservations: int
