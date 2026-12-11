"""Read-side queries. Plain parameterized SQL returning dicts shaped for models.py."""
import json
import sqlite3

from ..database import fetch_all, fetch_one


def get_employee(conn: sqlite3.Connection, employee_id: int | None) -> dict | None:
    if employee_id is None:
        return None
    return fetch_one(conn, "SELECT id, name, email, manager_id FROM employees WHERE id = ?", (employee_id,))


def get_flight(conn: sqlite3.Connection, flight_id: int) -> dict | None:
    return fetch_one(conn, "SELECT * FROM flights WHERE id = ?", (flight_id,))


def list_flights(conn, origin=None, destination=None, date=None, cabin=None) -> list[dict]:
    clauses, params = [], []
    for col, val in (("origin", origin), ("destination", destination), ("cabin", cabin)):
        if val:
            clauses.append(f"{col} = ?")
            params.append(val.upper() if col != "cabin" else val.lower())
    if date:  # local departure date; departure_time starts with YYYY-MM-DD
        clauses.append("substr(departure_time, 1, 10) = ?")
        params.append(date)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return fetch_all(conn, f"SELECT * FROM flights {where} ORDER BY departure_time, price", params)


def list_threads(conn) -> list[dict]:
    return fetch_all(conn, """
        SELECT th.id, th.subject, th.employee_id, e.name AS employee_name,
               th.trip_id, t.status AS trip_status,
               (SELECT substr(replace(m.body, char(10), ' '), 1, 120) FROM messages m
                  WHERE m.thread_id = th.id ORDER BY m.created_at DESC, m.id DESC LIMIT 1) AS latest_message_preview,
               (SELECT MAX(m.created_at) FROM messages m WHERE m.thread_id = th.id) AS latest_message_at,
               EXISTS(SELECT 1 FROM recoveries r WHERE r.trip_id = th.trip_id AND r.status = 'open') AS disrupted,
               CASE WHEN EXISTS(SELECT 1 FROM gmail_threads g WHERE g.thread_id = th.id) THEN 'gmail' ELSE 'simulated' END AS source
        FROM threads th
        JOIN employees e ON e.id = th.employee_id
        LEFT JOIN trips t ON t.id = th.trip_id
        ORDER BY latest_message_at DESC, th.id DESC
    """)


def get_trip(conn, trip_id: int) -> dict | None:
    trip = fetch_one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        return None
    trip["preferences"] = json.loads(trip.pop("preferences_json") or "{}")
    employee = get_employee(conn, trip["employee_id"])
    trip["employee"] = employee
    trip["manager"] = get_employee(conn, employee["manager_id"])
    thread = fetch_one(conn, "SELECT id FROM threads WHERE trip_id = ?", (trip_id,))
    trip["thread_id"] = thread["id"] if thread else None
    history = fetch_all(conn, "SELECT * FROM bookings WHERE trip_id = ? ORDER BY id", (trip_id,))
    for b in history:
        b["flight"] = get_flight(conn, b["flight_id"])
        b["change"] = json.loads(b.pop("change_json")) if b.get("change_json") else None
    trip["bookings"] = history
    trip["booking"] = next((b for b in history if b["status"] == "confirmed"), None)
    trip["recoveries"] = fetch_all(conn, "SELECT r.*, d.type AS event_type, d.delay_minutes FROM recoveries r JOIN disruptions d ON d.id = r.disruption_id "
                                         "WHERE r.trip_id = ? ORDER BY r.id", (trip_id,))
    trip["approvals"] = [_approval_detail(conn, a) for a in fetch_all(conn, "SELECT * FROM approvals WHERE trip_id = ? ORDER BY id", (trip_id,))]
    return trip


def _approval_detail(conn, a: dict) -> dict:
    mgr = get_employee(conn, a["approver_id"]) or {"name": "?", "email": "?"}
    a["approver_name"], a["approver_email"] = mgr["name"], mgr["email"]
    a["flight"] = get_flight(conn, a["flight_id"])
    a["exceptions"] = json.loads(a.pop("exceptions_json") or "[]")
    a["employee_authorized"] = a.pop("authorization_json") is not None
    orig = fetch_one(conn, "SELECT booked_price FROM bookings WHERE id = ?", (a["replaces_booking_id"],)) if a.get("replaces_booking_id") else None
    a["original_price_cents"] = round(orig["booked_price"] * 100) if orig else None
    a["incremental_cost_cents"] = (a["approved_price_cents"] - a["original_price_cents"]) if orig and a.get("approved_price_cents") is not None else None
    mail = fetch_one(conn, "SELECT subject, body, created_at FROM outbox WHERE approval_id = ? ORDER BY id DESC LIMIT 1", (a["id"],))
    a["manager_email"] = mail
    return a


def get_thread(conn, thread_id: int) -> dict | None:
    thread = fetch_one(conn, "SELECT * FROM threads WHERE id = ?", (thread_id,))
    if not thread:
        return None
    return {
        "id": thread["id"],
        "subject": thread["subject"],
        "created_at": thread["created_at"],
        "employee": get_employee(conn, thread["employee_id"]),
        "messages": fetch_all(
            conn, "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at, id", (thread_id,)
        ),
        "trip": get_trip(conn, thread["trip_id"]) if thread["trip_id"] else None,
    }
