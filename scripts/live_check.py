"""Live end-to-end check against the real LLM (needs OPENAI_API_KEY in .env). Uses a throwaway database.

    .venv/bin/python scripts/live_check.py
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["DATABASE_PATH"] = str(Path(tempfile.mkdtemp()) / "live.db")

from backend.database import connect  # noqa: E402  (importing the package loads .env)
from backend.seed import seed  # noqa: E402
from backend.services import llm, workflow  # noqa: E402

if not llm.llm_configured():
    sys.exit("OPENAI_API_KEY is empty. Fill it in .env first.")
seed()


def show(step, r):
    c = connect()
    msgs = c.execute("SELECT direction, subject, body FROM messages WHERE thread_id = ? ORDER BY id DESC LIMIT 1", (r.thread_id,)).fetchone()
    trip = c.execute("SELECT origin, destination, departure_date, arrival_before, status, revision FROM trips WHERE id = ?", (r.trip_id,)).fetchone()
    print(f"\n=== {step}\naction={r.action} booking={r.booking_id} approval={r.approval_id}\ntrip={dict(trip)}\n--- reply: {msgs['subject']}\n{msgs['body']}")
    c.close()


r = workflow.handle_incoming_email(employee_id=3, subject="Chicago trip", body="Hi, I need to get to Chicago for a client workshop next week.")
show("1. incomplete request", r)
r = workflow.handle_incoming_email(thread_id=r.thread_id, body="Leaving from Boston next Tuesday, I'd like a morning flight and need to arrive by 6pm.")
show("2. missing info supplied", r)
r = workflow.handle_incoming_email(thread_id=r.thread_id, body="Option 1 looks good, please go ahead and book it.")
show("3. selection + authorization", r)
