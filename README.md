# Travel Agent (Sprint 1 skeleton)

Email-based corporate travel agent. Sprint 1 = running backend + frontend + seeded SQLite + read-only inbox.
Stack: FastAPI/Pydantic, React/Vite/TypeScript, SQLite (plain parameterized SQL, no ORM).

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
.venv/bin/python -m pytest
```

## API (read-only)

`GET /health`, `/api/threads`, `/api/threads/{id}`, `/api/trips/{id}`,
`/api/flights?origin=&destination=&date=YYYY-MM-DD&cabin=`, `/api/policy`. OpenAPI docs at `/docs`.

## Config

See `.env.example` (all optional; set as shell env vars).

## Not yet implemented

LLM, email interpretation, flight ranking, policy evaluation/enforcement, booking, approvals, disruptions, auth.
