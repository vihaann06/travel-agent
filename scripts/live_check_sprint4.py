"""Live (real LLM) smoke test for Sprint 4 on a throwaway database:  .venv/bin/python scripts/live_check_sprint4.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["DATABASE_PATH"] = str(Path(tempfile.mkdtemp()) / "live4.db")

from backend.database import connect  # noqa: E402
from backend.seed import seed  # noqa: E402
from backend.services import llm, workflow  # noqa: E402

if not llm.llm_configured():
    sys.exit("OPENAI_API_KEY is empty.")
seed()
MARIA = "maria.chen@acme-corp.example"


def last(thread_id, n=1):
    c = connect()
    rows = c.execute("SELECT subject, body FROM messages WHERE thread_id = ? AND direction='outbound' ORDER BY id DESC LIMIT ?", (thread_id, n)).fetchall()
    c.close()
    return rows


def show(title, action, thread_id):
    c = connect()
    t = c.execute("SELECT t.status, t.revision, t.departure_date, t.destination FROM trips t JOIN threads th ON th.trip_id=t.id WHERE th.id=?", (thread_id,)).fetchone()
    b = c.execute("SELECT b.id, b.flight_id, b.status FROM bookings b JOIN threads th ON th.trip_id=b.trip_id WHERE th.id=? ORDER BY b.id", (thread_id,)).fetchall()
    c.close()
    r = last(thread_id)[0]
    print(f"\n=== {title}\naction={action} trip={dict(t)} bookings={[tuple(x) for x in b]}\n--- {r['subject']}\n{r['body']}")


r = workflow.handle_incoming_email(employee_id=3, subject="Chicago trip", body="Hi, I need to go to Chicago from Boston sometime next week.")
show("1. vague date must not be invented", r.action, r.thread_id)
v = r
r = workflow.handle_incoming_email(thread_id=v.thread_id, body="Next Tuesday please, morning flight, I'd like to arrive by 6pm Central.")
show("2. 'next Tuesday' is specific -> options", r.action, r.thread_id)
r = workflow.handle_incoming_email(thread_id=v.thread_id, body="What about option 2? Is it much different from option 1?")
show("3. asking about an option must NOT book", r.action, r.thread_id)
r = workflow.handle_incoming_email(thread_id=v.thread_id, body="Ok, please book option 1.")
show("4. explicit booking", r.action, r.thread_id)
r = workflow.handle_incoming_email(thread_id=v.thread_id, body="Can you find me an earlier flight instead? Just looking for now, don't change anything yet.")
show("5. explore alternatives for a booked trip", r.action, r.thread_id)
r = workflow.handle_incoming_email(thread_id=v.thread_id, body="Please cancel my trip.")
show("6. cancellation", r.action, r.thread_id)

r = workflow.handle_incoming_email(employee_id=4, subject="Urgent Chicago", body="Please book me Boston to Chicago this Thursday, economy. Go ahead and book whatever is best.")
show("7. short notice -> approval requested", r.action, r.thread_id)
c = connect()
box = c.execute("SELECT subject, body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()
c.close()
print(f"\n--- manager email (approval {r.approval_id}): {box['subject']}\n{box['body']}")
m = workflow.handle_manager_email(sender=MARIA, body=f"APPROVE {r.approval_id}", trip_id=r.trip_id)
show("8. manager approves", m.action, r.thread_id)
