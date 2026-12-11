"""Airport metadata (country, UTC offset) from data/seed/airports.json."""
import json
from datetime import datetime, tzinfo
from functools import lru_cache

from ..database import ROOT


@lru_cache(maxsize=1)
def load_airports() -> dict[str, dict]:
    return json.loads((ROOT / "data" / "seed" / "airports.json").read_text())


def airport_tz(code: str) -> tzinfo | None:
    a = load_airports().get(code)
    return datetime.fromisoformat(f"2000-01-01T00:00:00{a['utc_offset']}").tzinfo if a else None


def is_domestic(origin: str, destination: str) -> bool:
    a = load_airports()
    co, cd = a.get(origin, {}).get("country"), a.get(destination, {}).get("country")
    return co is not None and co == cd


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def hm(minutes: int) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m"


def parse_dt(value: str, default_tz: tzinfo | None = None) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.replace(tzinfo=default_tz) if dt.tzinfo is None and default_tz else dt


def fmt_local(dt: datetime) -> str:
    h = dt.hour
    off = dt.strftime("%z")
    return f"{dt:%b} {dt.day} {h % 12 or 12}:{dt:%M} {'AM' if h < 12 else 'PM'} (UTC{off[:3]}:{off[3:]})"
