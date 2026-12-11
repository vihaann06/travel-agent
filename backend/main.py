"""FastAPI app: read-only endpoints for Sprint 1.  Run from repo root: uvicorn backend.main:app --reload"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import models
from .database import get_db
from .seed import seed_if_empty
from .services import queries
from .services.options import evaluate_trip_options
from .services.policy import load_policy


@asynccontextmanager
async def lifespan(app: FastAPI):
    seed_if_empty()  # creates schema; seeds only when the DB is empty
    yield


app = FastAPI(title="Travel Agent API", lifespan=lifespan)


@app.get("/health", response_model=models.Health)
def health():
    return {"status": "ok"}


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
def trip_options(trip_id: int, mode: models.BookingMode = "new_booking"):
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
