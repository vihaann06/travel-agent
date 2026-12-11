"""Pydantic response models for the read-only API."""
from typing import Any, Literal

from pydantic import BaseModel

Cabin = Literal["economy", "premium_economy", "business", "first"]
TripStatus = Literal["draft", "options_proposed", "awaiting_approval", "booked", "cancelled"]


class Health(BaseModel):
    status: Literal["ok"]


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


class Booking(BaseModel):
    id: int
    trip_id: int
    flight_id: int
    booked_price: float
    status: Literal["confirmed", "cancelled"]
    created_at: str
    flight: Flight | None = None


class Approval(BaseModel):
    id: int
    trip_id: int
    trip_revision: int
    flight_id: int
    approver_id: int
    status: Literal["pending", "approved", "rejected"]
    reason: str | None
    created_at: str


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
    booking: Booking | None
    approvals: list[Approval]


class ThreadSummary(BaseModel):
    id: int
    subject: str
    employee_id: int
    employee_name: str
    trip_id: int | None
    trip_status: TripStatus | None
    latest_message_preview: str | None
    latest_message_at: str | None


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
    params: dict[str, Any]


class Policy(BaseModel):
    version: int
    currency: str
    enforced: bool
    rules: list[PolicyRule]
