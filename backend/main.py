"""FastAPI app: read-only endpoints for Sprint 1.  Run from repo root: uvicorn backend.main:app --reload"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import models
from .database import fetch_all, fetch_one, get_db
from .seed import seed_if_empty
from .services import gmail_adapter, llm, queries
from .services.disruptions import DisruptionEvent, DisruptionResult, handle_flight_disruption
from .services.workflow import (CommunicationResult, ManagerResult, WorkflowError, WorkflowResult, handle_incoming_email,
                                handle_manager_email, retry_communication)
from .services.options import evaluate_trip_options
from .services.policy import load_policy


@asynccontextmanager
async def lifespan(app: FastAPI):
    seed_if_empty()  # creates schema; seeds only when the DB is empty
    gmail_adapter.start_runtime()  # no-op unless GMAIL_ENABLED=true and fully configured
    try:
        yield
    finally:
        gmail_adapter.stop_runtime()


app = FastAPI(title="Travel Agent API", lifespan=lifespan)


@app.exception_handler(llm.LLMConfigError)
async def _llm_config_error(_: Request, exc: llm.LLMConfigError):
    return JSONResponse(status_code=503, content={"detail": {"code": "llm_not_configured", "message": str(exc)}})


@app.exception_handler(llm.LLMError)
async def _llm_error(_: Request, exc: llm.LLMError):
    return JSONResponse(status_code=502, content={"detail": {"code": "llm_error", "message": str(exc)}})


@app.exception_handler(WorkflowError)
async def _workflow_error(_: Request, exc: WorkflowError):
    return JSONResponse(status_code=exc.status_code, content={"detail": {"code": "workflow_error", "message": str(exc)}})


@app.get("/health", response_model=models.Health)
def health():
    return {"status": "ok", "llm_configured": llm.llm_configured()}


@app.get("/api/gmail/status", response_model=models.GmailStatus)
def gmail_status():
    return gmail_adapter.get_runtime().status()


@app.get("/api/threads", response_model=list[models.ThreadSummary])
def threads():
    with get_db() as conn:
        return queries.list_threads(conn)


@app.get("/api/threads/{thread_id}", response_model=models.ThreadDetail)
def thread(thread_id: int):
    with get_db() as conn:
        result = queries.get_thread(conn, thread_id)
    if not result:
        raise HTTPException(404, f"Thread {thread_id} not found")
    return result


@app.get("/api/trips/{trip_id}", response_model=models.TripDetail)
def trip(trip_id: int):
    with get_db() as conn:
        result = queries.get_trip(conn, trip_id)
    if not result:
        raise HTTPException(404, f"Trip {trip_id} not found")
    return result


@app.get("/api/trips/{trip_id}/options", response_model=models.OptionsResult)
def trip_options(trip_id: int, mode: models.BookingMode | None = None):
    """Read-only: search, policy evaluation and ranking for the trip's current constraints."""
    with get_db() as conn:
        result = evaluate_trip_options(conn, trip_id, mode=mode)
    if not result:
        raise HTTPException(404, f"Trip {trip_id} not found")
    return result


@app.get("/api/flights", response_model=list[models.Flight])
def flights(
    origin: str | None = None,
    destination: str | None = None,
    date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="Local departure date"),
    cabin: models.Cabin | None = None,
):
    with get_db() as conn:
        return queries.list_flights(conn, origin, destination, date, cabin)


@app.get("/api/policy", response_model=models.Policy)
def policy():
    return load_policy()


class EmailIn(BaseModel):
    body: str


class NewThreadIn(BaseModel):
    employee_id: int
    subject: str
    body: str


@app.post("/api/threads/{thread_id}/emails", response_model=WorkflowResult)
def submit_email(thread_id: int, email: EmailIn):
    """Simulated inbound email on an existing thread; runs the full workflow and returns what was done."""
    return handle_incoming_email(thread_id=thread_id, body=email.body)


@app.post("/api/threads", response_model=WorkflowResult)
def new_thread(req: NewThreadIn):
    """Simulated inbound email that opens a new thread and trip for an existing employee."""
    return handle_incoming_email(employee_id=req.employee_id, subject=req.subject, body=req.body)


class ManagerEmailIn(BaseModel):
    sender: str
    body: str
    trip_id: int | None = None  # the thread the reply belongs to (like an In-Reply-To header); validated against the approval


@app.post("/api/manager-emails", response_model=ManagerResult)
def manager_email(req: ManagerEmailIn):
    """Simulated inbound email from a manager. Parsed and executed deterministically (APPROVE <id> / REJECT <id>)."""
    return handle_manager_email(sender=req.sender, body=req.body, trip_id=req.trip_id)


@app.post("/api/communications/{communication_id}/retry", response_model=CommunicationResult)
def retry_comm(communication_id: int):
    """Re-compose and deliver a failed email from its stored context. Never repeats a booking or approval."""
    return retry_communication(communication_id)


@app.get("/api/trips/{trip_id}/communications", response_model=list[models.CommunicationOut])
def trip_communications(trip_id: int):
    with get_db() as conn:
        return fetch_all(conn, "SELECT id, kind, status, error, recipient, approval_id, created_at, sent_at FROM communications "
                               "WHERE trip_id = ? ORDER BY id", (trip_id,))


@app.post("/api/flight-events", response_model=DisruptionResult)
def flight_event(event: DisruptionEvent):
    """Simulated provider webhook: flight cancellation or delay. Idempotent on event_id."""
    return handle_flight_disruption(event)


@app.get("/api/flight-operations", response_model=list[models.FlightOps])
def flight_operations():
    """Flights with their number of active (confirmed) reservations, for the Flight Operations dialog."""
    with get_db() as conn:
        return fetch_all(conn, """SELECT f.*, (SELECT COUNT(*) FROM bookings b WHERE b.flight_id = f.id AND b.status = 'confirmed') AS active_reservations
                                  FROM flights f ORDER BY f.departure_time, f.id""")


@app.get("/api/employees", response_model=list[models.Employee])
def employees():
    with get_db() as conn:
        return fetch_all(conn, "SELECT id, name, email, manager_id FROM employees ORDER BY id")


@app.get("/api/trips/{trip_id}/events", response_model=list[models.EventOut])
def trip_events(trip_id: int):
    """Workflow events (decision history) for a trip, oldest first."""
    import json
    with get_db() as conn:
        if not fetch_one(conn, "SELECT id FROM trips WHERE id = ?", (trip_id,)):
            raise HTTPException(404, f"Trip {trip_id} not found")
        rows = fetch_all(conn, """
            SELECT e.id, e.event_type, e.payload_json, e.created_at FROM events e
            WHERE json_extract(e.payload_json, '$.trip_id') = ?
               OR json_extract(e.payload_json, '$.thread_id') IN (SELECT id FROM threads WHERE trip_id = ?)
            ORDER BY e.created_at, e.id""", (trip_id, trip_id))
    return [{"id": r["id"], "event_type": r["event_type"], "created_at": r["created_at"], "payload": json.loads(r["payload_json"])} for r in rows]
