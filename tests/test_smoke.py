import sqlite3

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    from backend.main import app

    with TestClient(app) as c:  # runs lifespan -> init + seed
        yield c


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_threads_list(client):
    threads = client.get("/api/threads").json()
    assert len(threads) == 6
    assert {t["trip_status"] for t in threads} == {"draft", "options_proposed", "booked"}
    assert all(t["latest_message_preview"] and t["employee_name"] for t in threads)


def test_thread_detail_has_messages_and_trip(client):
    t = client.get("/api/threads/3").json()
    assert [m["direction"] for m in t["messages"]] == ["inbound", "outbound", "inbound", "outbound"]
    assert t["trip"]["booking"]["flight"]["flight_number"] == "VS 4"
    assert t["trip"]["manager"]["name"] == "David Okafor"
    draft = client.get("/api/threads/1").json()["trip"]
    assert draft["origin"] is None and draft["booking"] is None


def test_trip_and_404s(client):
    assert client.get("/api/trips/2").json()["destination"] == "SFO"
    assert client.get("/api/trips/999").status_code == 404
    assert client.get("/api/threads/999").status_code == 404


def test_flights_and_filters(client):
    all_flights = client.get("/api/flights").json()
    assert len(all_flights) >= 20
    sfo = client.get("/api/flights", params={"origin": "BOS", "destination": "SFO", "cabin": "economy"}).json()
    assert sfo and all(f["destination"] == "SFO" and f["cabin"] == "economy" for f in sfo)
    assert client.get("/api/flights", params={"date": "bad"}).status_code == 422


def test_policy(client):
    p = client.get("/api/policy").json()
    assert [r["id"] for r in p["rules"]] == [
        "absolute_fare_cap", "price_premium_approval", "short_haul_economy", "advance_booking_approval",
        "rebooking_cost_approval",
    ]


def test_seed_is_repeatable(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "s.db"))
    from backend.seed import seed

    first, second = seed(), seed()
    assert first == second
    conn = sqlite3.connect(tmp_path / "s.db")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_flight_durations_consistent(client):
    from datetime import datetime

    for f in client.get("/api/flights").json():
        dep, arr = datetime.fromisoformat(f["departure_time"]), datetime.fromisoformat(f["arrival_time"])
        assert (arr - dep).total_seconds() / 60 == f["duration_minutes"]
