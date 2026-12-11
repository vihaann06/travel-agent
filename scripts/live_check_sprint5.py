"""Live (real LLM) demo check for Sprint 5 on a throwaway database:  .venv/bin/python scripts/live_check_sprint5.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["DATABASE_PATH"] = str(Path(tempfile.mkdtemp()) / "live5.db")

from backend.database import connect  # noqa: E402
from backend.seed import seed  # noqa: E402
from backend.services import llm, workflow  # noqa: E402
from backend.services.disruptions import DisruptionEvent, handle_flight_disruption  # noqa: E402

if not llm.llm_configured():
    sys.exit("OPENAI_API_KEY is empty.")
seed()


def last_email(thread_id):
    c = connect()
    r = c.execute("SELECT subject, body FROM messages WHERE thread_id = ? AND direction='outbound' ORDER BY id DESC LIMIT 1", (thread_id,)).fetchone()
    c.close()
    return f"--- {r['subject']}\n{r['body']}"


def state():
    c = connect()
    b = [tuple(x) for x in c.execute("SELECT id, flight_id, booked_price, status FROM bookings WHERE trip_id = 3 ORDER BY id")]
    rec = [tuple(x) for x in c.execute("SELECT id, impact, status, resolution FROM recoveries")]
    seats = {r[0]: r[1] for r in c.execute("SELECT id, available_seats FROM flights WHERE id IN (20, 22)")}
    c.close()
    return f"bookings={b} recoveries={rec} seats(VS4 #20, DL1 #22)={seats}"


r = handle_flight_disruption(DisruptionEvent(event_id="live-1", flight_id=20, type="cancellation"))
print("=== 1. VS 4 cancelled ->", r.model_dump(include={"affected_count", "notified_count", "recoveries_started"}), r.affected_trips[0].action)
print(state()); print(last_email(3))
w = workflow.handle_incoming_email(thread_id=3, body="Oh no. Please book the first alternative.")
print("\n=== 2. Elena replies ->", w.action); print(state()); print(last_email(3))

import json
c = connect()
for row in c.execute("select payload_json from events where event_type in ('agent.interpreted') order by id desc limit 1"):
    print("\nINTERPRETED:", row[0])
for row in c.execute("select payload_json from events where event_type='agent.decision' order by id desc limit 1"):
    print("DECISION:", row[0])
