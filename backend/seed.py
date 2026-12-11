"""Idempotent seeding from data/seed/*.json.  Run: python -m backend.seed

All seed dates are relative to a fixed demo clock (DEMO_NOW, default 2026-12-07T15:00:00Z),
written in the JSON as "D+10" (date) or "D-3 14:05" (UTC time) or "D+10 18:00-08:00" (local time).
Rows have explicit ids and are upserted, so re-running never duplicates anything.
"""
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

from .database import ROOT, get_db, init_db, upsert, fetch_one

SEED_DIR = ROOT / "data" / "seed"
DEFAULT_DEMO_NOW = "2026-12-07T15:00:00Z"


def demo_now() -> datetime:
    raw = os.environ.get("DEMO_NOW", DEFAULT_DEMO_NOW)
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


def _day(spec_day: str) -> date:
    m = re.fullmatch(r"D([+-]\d+)", spec_day)
    if not m:
        raise ValueError(f"bad day spec: {spec_day!r}")
    return demo_now().date() + timedelta(days=int(m.group(1)))


def rel_date(spec: str | None) -> str | None:
    return _day(spec).isoformat() if spec else None


def rel_utc(spec: str) -> str:
    """'D-3 14:05' -> '2026-12-04T14:05:00Z'"""
    d, t = spec.split(" ")
    return f"{_day(d).isoformat()}T{t}:00Z"


def rel_local(spec: str | None) -> str | None:
    """'D+10 18:00-08:00' -> '2026-12-17T18:00:00-08:00'"""
    if not spec:
        return None
    m = re.fullmatch(r"(D[+-]\d+) (\d\d:\d\d)([+-]\d\d:\d\d)", spec)
    if not m:
        raise ValueError(f"bad local time spec: {spec!r}")
    return f"{_day(m.group(1)).isoformat()}T{m.group(2)}:00{m.group(3)}"


def _load(name: str):
    return json.loads((SEED_DIR / name).read_text())


def _flight_row(f: dict, airports: dict) -> dict:
    o_off, d_off = airports[f["origin"]]["utc_offset"], airports[f["destination"]]["utc_offset"]
    dep = datetime.fromisoformat(f"{_day('D%+d' % f['day']).isoformat()}T{f['dep']}:00{o_off}")
    arr = (dep + timedelta(minutes=f["duration_minutes"])).astimezone(
        datetime.fromisoformat(f"2000-01-01T00:00:00{d_off}").tzinfo
    )
    return {
        "id": f["id"], "airline": f["airline"], "flight_number": f["flight_number"],
        "origin": f["origin"], "destination": f["destination"],
        "departure_time": dep.isoformat(), "arrival_time": arr.isoformat(),
        "duration_minutes": f["duration_minutes"], "cabin": f["cabin"], "price": f["price"],
        "available_seats": f["available_seats"], "status": f["status"],
    }


def seed() -> dict[str, int]:
    init_db()
    airports, employees, flights = _load("airports.json"), _load("employees.json"), _load("flights.json")
    data = _load("threads.json")
    with get_db() as conn:
        # Managers first so manager_id FKs resolve.
        for e in sorted(employees, key=lambda e: e["manager_id"] is not None):
            upsert(conn, "employees", e)
        for f in flights:
            upsert(conn, "flights", _flight_row(f, airports))
        for t in data["trips"]:
            upsert(conn, "trips", {
                "id": t["id"], "employee_id": t["employee_id"], "origin": t["origin"],
                "destination": t["destination"], "departure_date": rel_date(t["departure_date"]),
                "arrival_before": rel_local(t["arrival_before"]), "cabin_preference": t["cabin_preference"],
                "preferences_json": json.dumps(t["preferences"]), "status": t["status"],
                "revision": t["revision"], "created_at": rel_utc(t["created"]), "updated_at": rel_utc(t["updated"]),
            })
        for th in data["threads"]:
            upsert(conn, "threads", {
                "id": th["id"], "employee_id": th["employee_id"], "trip_id": th["trip_id"],
                "subject": th["subject"], "created_at": rel_utc(th["created"]),
            })
        for m in data["messages"]:
            created = rel_utc(m["at"])
            upsert(conn, "messages", {
                "id": m["id"], "thread_id": m["thread_id"], "sender": m["sender"],
                "recipient": m["recipient"], "body": m["body"], "direction": m["direction"], "created_at": created,
            })
            upsert(conn, "events", {
                "id": m["id"],
                "event_type": "email.received" if m["direction"] == "inbound" else "email.sent",
                "payload_json": json.dumps({"message_id": m["id"], "thread_id": m["thread_id"]}),
                "created_at": created,
            })
        for pr in data.get("proposals", []):  # option order as listed in the seeded agent email
            upsert(conn, "proposals", {"id": pr["id"], "trip_id": pr["trip_id"], "trip_revision": pr["trip_revision"],
                                       "flight_ids_json": json.dumps(pr["flight_ids"]), "created_at": rel_utc(pr["created"])})
        for b in data["bookings"]:
            created = rel_utc(b["created"])
            upsert(conn, "bookings", {
                "id": b["id"], "trip_id": b["trip_id"], "flight_id": b["flight_id"],
                "booked_price": b["booked_price"], "status": b["status"], "created_at": created,
            })
            upsert(conn, "events", {
                "id": 1000 + b["id"], "event_type": "booking.confirmed",
                "payload_json": json.dumps({"booking_id": b["id"], "trip_id": b["trip_id"]}),
                "created_at": created,
            })
        return {t: fetch_one(conn, f"SELECT COUNT(*) AS n FROM {t}")["n"]
                for t in ("employees", "trips", "threads", "messages", "flights", "bookings", "events")}


def seed_if_empty() -> None:
    init_db()
    with get_db() as conn:
        empty = fetch_one(conn, "SELECT COUNT(*) AS n FROM employees")["n"] == 0
    if empty:
        seed()


if __name__ == "__main__":
    print("Seeded:", seed())
