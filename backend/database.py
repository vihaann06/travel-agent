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

-- status: confirmed = active reservation; replaced/cancelled = preserved history. One confirmed booking per trip (see POST_SCHEMA).
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    booked_price REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('confirmed','replaced','cancelled')),
    created_at TEXT NOT NULL,
    replaces_booking_id INTEGER REFERENCES bookings(id),
    replaced_by_booking_id INTEGER REFERENCES bookings(id),
    closed_at TEXT,
    change_json TEXT   -- replacement audit: original/new flight and fare, incremental cost
);

-- A manager approval request. authorization_json records that (and how) the employee authorized the booking/replacement;
-- rows without it (created before Sprint 4) can never be executed. approved_price_cents/exceptions_json snapshot the terms
-- the manager is asked to approve. Statuses: pending -> approved | rejected | invalidated.
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    trip_revision INTEGER NOT NULL,
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    approver_id INTEGER NOT NULL REFERENCES employees(id),
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','invalidated')),
    reason TEXT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'new_booking' CHECK (kind IN ('new_booking','replacement')),
    replaces_booking_id INTEGER REFERENCES bookings(id),
    approved_price_cents INTEGER,
    exceptions_json TEXT,
    authorization_json TEXT,
    manager_email_status TEXT NOT NULL DEFAULT 'queued' CHECK (manager_email_status IN ('pending','queued','failed')),
    decided_at TEXT,
    decided_by TEXT,
    invalidated_reason TEXT,
    executed_booking_id INTEGER REFERENCES bookings(id)
);

-- Ordered flight options shown to the employee for a given trip revision (so "Option 2" resolves correctly).
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    trip_revision INTEGER NOT NULL,
    flight_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    invalidated_reason TEXT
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

-- Every outgoing email is queued here with the verified context it will be composed from, then composed by the LLM and
-- delivered (employee thread message or simulated outbox). A failed composition can be retried without redoing any action.
CREATE TABLE IF NOT EXISTS communications (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('employee_reply','manager_approval_request')),
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    thread_id INTEGER REFERENCES threads(id),
    approval_id INTEGER REFERENCES approvals(id),
    recipient TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','sent','failed')),
    error TEXT,
    context_json TEXT NOT NULL,
    message_id INTEGER REFERENCES messages(id),
    outbox_id INTEGER REFERENCES outbox(id),
    created_at TEXT NOT NULL,
    sent_at TEXT
);

-- External flight events (simulated provider). event_id is the idempotency key. before/after hold the flight's status and times.
CREATE TABLE IF NOT EXISTS disruptions (
    id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    type TEXT NOT NULL CHECK (type IN ('cancellation','delay')),
    delay_minutes INTEGER,
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    result_json TEXT
);

-- A recovery case: an active reservation whose flight was disrupted. While open, replacements for the trip are evaluated as
-- involuntary disruption replacements (no advance-booking rule) across email turns and manager approvals.
CREATE TABLE IF NOT EXISTS recoveries (
    id INTEGER PRIMARY KEY,
    disruption_id INTEGER NOT NULL REFERENCES disruptions(id),
    trip_id INTEGER NOT NULL REFERENCES trips(id),
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    impact TEXT NOT NULL CHECK (impact IN ('cancelled','delay_violates_constraints')),
    status TEXT NOT NULL CHECK (status IN ('open','resolved','closed')),
    resolution TEXT,
    resolution_booking_id INTEGER REFERENCES bookings(id),
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Gmail adapter state (Sprint 6A). Business tables are untouched; these only map Gmail ids to internal ids.
CREATE TABLE IF NOT EXISTS gmail_threads (
    gmail_thread_id TEXT PRIMARY KEY,
    thread_id INTEGER NOT NULL UNIQUE REFERENCES threads(id),
    subject TEXT NOT NULL,
    last_rfc_message_id TEXT,          -- RFC 2822 Message-ID of the newest message, for In-Reply-To
    references_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

-- One row per Gmail message we have seen; 'done' rows are never reprocessed.
CREATE TABLE IF NOT EXISTS gmail_inbound (
    gmail_message_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('processing','done','failed','gave_up','ignored')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    thread_id INTEGER REFERENCES threads(id),
    updated_at TEXT NOT NULL
);

-- Delivery status per outbound messages row. 'sent' rows are never resent.
CREATE TABLE IF NOT EXISTS gmail_deliveries (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id),
    gmail_thread_id TEXT,
    gmail_message_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('sending','sent','failed','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

-- Delivery status of approval requests sent to the real manager (rows of the simulated outbox table).
CREATE TABLE IF NOT EXISTS gmail_outbox_deliveries (
    outbox_id INTEGER PRIMARY KEY REFERENCES outbox(id),
    gmail_message_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('sending','sent','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE TABLE IF NOT EXISTS gmail_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


POST_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_bookings_active_trip ON bookings(trip_id) WHERE status = 'confirmed';
CREATE UNIQUE INDEX IF NOT EXISTS uq_recoveries_open ON recoveries(booking_id) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending ON approvals(trip_id, trip_revision, flight_id, approver_id) WHERE status = 'pending';
"""

_REBUILD = {
    # table -> (marker column that only exists in the new layout, columns carried over from the old layout)
    "bookings": ("replaces_booking_id", "id, trip_id, flight_id, booked_price, status, created_at"),
    "approvals": ("authorization_json", "id, trip_id, trip_revision, flight_id, approver_id, status, reason, created_at"),
}


def _migrate_to_sprint4(path: Path) -> None:
    """Rebuild bookings/approvals (SQLite cannot alter CHECK constraints) preserving every row. Backs up the DB first."""
    import re
    import shutil
    probe = sqlite3.connect(path)
    try:
        old = [t for t, (marker, _) in _REBUILD.items()
               if {r[1] for r in probe.execute(f"PRAGMA table_info({t})")} and marker not in {r[1] for r in probe.execute(f"PRAGMA table_info({t})")}]
    finally:
        probe.close()
    if not old:
        return
    backup = path.with_name(path.stem + ".pre-sprint4.db")
    if not backup.exists():
        shutil.copy2(path, backup)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")
        for table in ("bookings", "approvals"):
            if table not in old:
                continue
            ddl = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", SCHEMA, re.S).group(0)
            conn.execute(ddl.replace(f"IF NOT EXISTS {table}", f"{table}_new"))
            conn.execute(f"INSERT INTO {table}_new ({_REBUILD[table][1]}) SELECT {_REBUILD[table][1]} FROM {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise RuntimeError(f"foreign key check failed after migration: {bad}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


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
    path = db_path()
    if path.exists() and path.stat().st_size > 0:
        _migrate_to_sprint4(path)
    with get_db() as conn:
        conn.executescript(SCHEMA)
        conn.executescript(POST_SCHEMA)
        # Additive migrations for databases created by earlier sprints.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        for col in ("external_id", "subject"):
            if col not in cols:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
        if "invalidated_reason" not in {r["name"] for r in conn.execute("PRAGMA table_info(proposals)")}:
            conn.execute("ALTER TABLE proposals ADD COLUMN invalidated_reason TEXT")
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
