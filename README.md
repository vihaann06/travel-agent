# Travel Agent

Email-based corporate travel agent. The LLM (OpenAI, structured outputs) only interprets emails and composes replies;
search, policy, ranking, authorization and booking are deterministic code. Email and flights are **simulated**.
Stack: FastAPI/Pydantic, React/Vite/TypeScript, SQLite (plain parameterized SQL, no ORM), OpenAI Python SDK.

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

## Config

See `.env.example`. Real shell environment variables override `.env`.

## Not yet implemented

Manager approval *responses*, replacement/cancellation booking, disruptions, Gmail adapter, auth.
