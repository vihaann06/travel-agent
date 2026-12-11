# Travel Agent

Email-based corporate travel agent. The LLM (OpenAI, structured outputs) only interprets emails and composes replies;
search, policy, ranking, authorization and booking are deterministic code. Email and flights are **simulated**.
Stack: FastAPI/Pydantic, React/Vite/TypeScript, SQLite (plain parameterized SQL, no ORM), OpenAI Python SDK.

## Approvals, changes and cancellation (Sprint 4)

- **Manager approval:** when an employee authorizes a flight that needs approval, a pending approval (with the exact fare, policy
  exceptions and the employee's authorization) is created and an LLM-composed email is queued to the manager's simulated outbox.
  The manager replies `APPROVE <id>` or `REJECT <id>` (own line; quoted text ignored). In the UI use the buttons under
  **Pending approvals**, or `POST /api/manager-emails {sender, body, trip_id}`. Processing is deterministic: sender must be the assigned
  manager, the approval must be pending, belong to the trip and revision, and fare / policy exceptions / availability are revalidated
  before booking. Changed terms invalidate the approval and the employee is told. Approvals created before Sprint 4 have no recorded
  employee authorization and can never be executed (the manager's APPROVE invalidates them and the employee is asked to reconfirm).
- **Booking authorization:** only explicit instructions ("please book option 2") book or change a reservation. Asking about an option does not.
- **Changes:** emails on a booked trip search for alternatives (with original fare and incremental cost); an explicit instruction swaps the
  reservation atomically (`booking.replace_booking`), and the original stays confirmed until the swap succeeds. Soft-preference changes do
  not start a new trip revision; hard-constraint changes do (stale proposals and pending approvals are voided).
- **Cancellation:** explicit requests cancel the booking, restore the seat, and void pending approvals. Idempotent.
  *Simulated provider assumption: full refund, no cancellation or exchange fees.*
- **Email delivery:** every outgoing email is queued with its verified facts and then composed by the LLM. If composition fails (e.g. the
  manager email), the action stands, the failure is shown in the UI, and **Retry** re-composes without repeating any booking or approval.
- **Database upgrade:** on first start the `bookings`/`approvals` tables are rebuilt in place (rows preserved) and a backup
  `travel_agent.pre-sprint4.db` is written next to the database.

## Flight disruptions (Sprint 5)

- **Simulate an event:** click **✈ Flight Ops** in the inbox header (or `POST /api/flight-events {event_id, flight_id, type: "cancellation"|"delay", delay_minutes}`).
  `handle_flight_disruption()` is idempotent on `event_id`, updates the flight (a delay shifts departure and arrival together,
  offsets preserved), finds every confirmed reservation on it, and proactively emails each traveler in their existing thread.
- **Impact:** cancelled flight -> recovery case; delay that breaks a mandatory requirement (arrival deadline, departure window/date) -> recovery
  case; delay that still satisfies everything -> schedule-update email only. Stale proposals/pending approvals for the flight are voided.
- **Recovery:** replacements are evaluated with the normal search/policy/ranking services in `disruption_replacement` mode (no advance-booking
  rule, rebooking-cost rule against the original fare) for as long as the case is open, including later email turns and manager approvals.
  Nothing is rebooked without the employee's explicit reply; approval-required options need the employee's authorization first.
- **Cancelled flights:** the booking record stays, but it is described as not usable, and its seats are not restored to inventory.
- **Demo:** Flight Ops -> cancel VS 4 (Elena Petrova) -> read her thread -> reply "Please book the first alternative."

## Configure the LLM

Put your key in `.env` at the repo root (already created, gitignored; see `.env.example`):

```env
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4.1-mini
DEMO_NOW=2026-12-07T15:00:00Z
```

The app starts without a key; sending an email then returns a clear `llm_not_configured` error (nothing is saved).
Restart the backend after editing `.env`.

## Setup (once)

```bash
cd travel-agent
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
(cd frontend && npm install)
```

## Run

Terminal 1 — backend (http://127.0.0.1:8000, creates and seeds `data/travel_agent.db` on first start):

```bash
cd travel-agent
.venv/bin/uvicorn backend.main:app --reload --port 8000
```

Terminal 2 — frontend (http://localhost:5173, proxies `/api` and `/health` to the backend):

```bash
cd travel-agent/frontend
npm run dev
```

## Database

```bash
.venv/bin/python -m backend.seed          # (re)seed; idempotent, safe to run repeatedly
rm data/travel_agent.db && .venv/bin/python -m backend.seed   # full reset
```

Seed data lives in `data/seed/*.json`. Dates are relative to a fixed demo clock
(`DEMO_NOW`, default `2026-12-07T15:00:00Z`), e.g. `D+10` = Dec 17. Timestamps are UTC ISO-8601;
flight times and `arrival_before` keep the airport-local UTC offset.

## Test

```bash
.venv/bin/python -m pytest                 # mocked LLM, no key needed
.venv/bin/python scripts/live_check.py     # optional: real LLM, 3-step conversation on a throwaway DB (needs OPENAI_API_KEY)
.venv/bin/python scripts/live_check_sprint4.py   # optional: real LLM, vague dates / option questions / approval / cancellation
```

## Try it in the UI

Open http://localhost:5173, click **+ New Email** (or reply in a thread), e.g. as Priya: *"I need to fly to Chicago next week."*
The agent asks for what is missing; reply *"From Boston next Tuesday morning, arrive by 6pm"*, then *"Option 1, please book it"*.
Seeded thread "Boston to SF on the 17th" accepts *"Option 2"* (maps to its listed flights). A last-minute request
(e.g. Marcus, Boston→Chicago this Thursday, "book it") creates a pending manager approval instead of a booking;
the manager email appears under Decision history.

## API (read-only)

`GET /health`, `/api/threads`, `/api/threads/{id}`, `/api/trips/{id}`, `/api/trips/{id}/options`, `/api/trips/{id}/events`,
`/api/employees`, `/api/flights?origin=&destination=&date=YYYY-MM-DD&cabin=`, `/api/policy`.
Workflow: `POST /api/threads/{id}/emails {body}` and `POST /api/threads {employee_id, subject, body}`. OpenAPI docs at `/docs`.

## Approvals, changes and cancellation (Sprint 4)

- **Manager approval:** when an employee authorizes a flight that needs approval, a pending approval (with the exact fare, policy
  exceptions and the employee's authorization) is created and an LLM-composed email is queued to the manager's simulated outbox.
  The manager replies `APPROVE <id>` or `REJECT <id>` (own line; quoted text ignored). In the UI use the buttons under
  **Pending approvals**, or `POST /api/manager-emails {sender, body, trip_id}`. Processing is deterministic: sender must be the assigned
  manager, the approval must be pending, belong to the trip and revision, and fare / policy exceptions / availability are revalidated
  before booking. Changed terms invalidate the approval and the employee is told. Approvals created before Sprint 4 have no recorded
  employee authorization and can never be executed (the manager's APPROVE invalidates them and the employee is asked to reconfirm).
- **Booking authorization:** only explicit instructions ("please book option 2") book or change a reservation. Asking about an option does not.
- **Changes:** emails on a booked trip search for alternatives (with original fare and incremental cost); an explicit instruction swaps the
  reservation atomically (`booking.replace_booking`), and the original stays confirmed until the swap succeeds. Soft-preference changes do
  not start a new trip revision; hard-constraint changes do (stale proposals and pending approvals are voided).
- **Cancellation:** explicit requests cancel the booking, restore the seat, and void pending approvals. Idempotent.
  *Simulated provider assumption: full refund, no cancellation or exchange fees.*
- **Email delivery:** every outgoing email is queued with its verified facts and then composed by the LLM. If composition fails (e.g. the
  manager email), the action stands, the failure is shown in the UI, and **Retry** re-composes without repeating any booking or approval.
- **Database upgrade:** on first start the `bookings`/`approvals` tables are rebuilt in place (rows preserved) and a backup
  `travel_agent.pre-sprint4.db` is written next to the database.

## Flight disruptions (Sprint 5)

- **Simulate an event:** click **✈ Flight Ops** in the inbox header (or `POST /api/flight-events {event_id, flight_id, type: "cancellation"|"delay", delay_minutes}`).
  `handle_flight_disruption()` is idempotent on `event_id`, updates the flight (a delay shifts departure and arrival together,
  offsets preserved), finds every confirmed reservation on it, and proactively emails each traveler in their existing thread.
- **Impact:** cancelled flight -> recovery case; delay that breaks a mandatory requirement (arrival deadline, departure window/date) -> recovery
  case; delay that still satisfies everything -> schedule-update email only. Stale proposals/pending approvals for the flight are voided.
- **Recovery:** replacements are evaluated with the normal search/policy/ranking services in `disruption_replacement` mode (no advance-booking
  rule, rebooking-cost rule against the original fare) for as long as the case is open, including later email turns and manager approvals.
  Nothing is rebooked without the employee's explicit reply; approval-required options need the employee's authorization first.
- **Cancelled flights:** the booking record stays, but it is described as not usable, and its seats are not restored to inventory.
- **Demo:** Flight Ops -> cancel VS 4 (Elena Petrova) -> read her thread -> reply "Please book the first alternative."

## Config

See `.env.example`. Real shell environment variables override `.env`.

## Not yet implemented

Flight disruption processing, Gmail adapter, auth.
