"""SQLite access: schema, connection helpers, and small parameterized-SQL utilities."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

ROOT = Path(__file__).resolve().parent.parent

# Timestamps: created_at/updated_at are UTC ISO-8601 ("2026-12-07T15:00:00Z").
# Flight times and trips.arrival_before are ISO-8601 with the airport-local UTC
# offset ("2026-12-17T14:00:00-05:00"), so local time is preserved.
SCHEMA = """
CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    manager_id INTEGER REFERENCES employees(id)
);

CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    origin TEXT,
    destination TEXT,
    departure_date TEXT,            -- local date at origin (YYYY-MM-DD)
    arrival_before TEXT,            -- ISO-8601 with destination-local offset
    cabin_preference TEXT CHECK (cabin_preference IN ('economy','premium_economy','business','first')),
    preferences_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (status IN ('draft','options_proposed','awaiting_approval','booked','cancelled')),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    trip_id INTEGER UNIQUE REFERENCES trips(id),
    subject TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    body TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, created_at, id);

CREATE TABLE IF NOT EXISTS flights (
    id INTEGER PRIMARY KEY,
    airline TEXT NOT NULL,
    flight_number TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    departure_time TEXT NOT NULL,   -- origin-local, with offset
    arrival_time TEXT NOT NULL,     -- destination-local, with offset
    duration_minutes INTEGER NOT NULL,
    cabin TEXT NOT NULL CHECK (cabin IN ('economy','premium_economy','business','first')),
    price REAL NOT NULL,
    available_seats INTEGER NOT NULL CHECK (available_seats >= 0),
    status TEXT NOT NULL CHECK (status IN ('scheduled','delayed','cancelled')),
    UNIQUE (flight_number, departure_time, cabin)
);
CREATE INDEX IF NOT EXISTS idx_flights_route ON flights(origin, destination, departure_time);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    booked_price REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('confirmed','cancelled')),
    created_at TEXT NOT NULL
);
-- At most one active booking per trip; cancelled history is unrestricted.
CREATE UNIQUE INDEX IF NOT EXISTS uq_bookings_active_trip ON bookings(trip_id) WHERE status = 'confirmed';

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    trip_revision INTEGER NOT NULL,
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    approver_id INTEGER NOT NULL REFERENCES employees(id),
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected')),
    reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (trip_id, trip_revision, flight_id, approver_id)
);

-- Ordered flight options shown to the employee for a given trip revision (so "Option 2" resolves correctly).
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    trip_revision INTEGER NOT NULL,
    flight_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Simulated outbound email that is not part of an employee thread (e.g. manager approval requests).
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    trip_id INTEGER REFERENCES trips(id),
    thread_id INTEGER REFERENCES threads(id),
    approval_id INTEGER REFERENCES approvals(id),
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def db_path() -> Path:
    p = Path(os.environ.get("DATABASE_PATH", ROOT / "data" / "travel_agent.db"))
    return p if p.is_absolute() else ROOT / p


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_db(immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Connection that commits on success, rolls back on error, always closes.

    immediate=True takes the write lock up front (BEGIN IMMEDIATE), so a read-check-write sequence is atomic.
    """
    conn = connect()
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(SCHEMA)
        # Additive migrations for databases created by earlier sprints.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        for col in ("external_id", "subject"):
            if col not in cols:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_external ON messages(external_id) WHERE external_id IS NOT NULL")


def fetch_all(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def fetch_one(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def execute(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> int:
    """Run one write statement; returns lastrowid."""
    return conn.execute(sql, params).lastrowid


def upsert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    """Insert or update by primary key `id`. `table` and column names come from code, never user input."""
    cols = list(row)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}"
    )
    conn.execute(sql, [row[c] for c in cols])


def record_event(conn: sqlite3.Connection, event_type: str, payload: dict, created_at: str) -> int:
    import json
    return execute(conn, "INSERT INTO events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
                   (event_type, json.dumps(payload), created_at))
