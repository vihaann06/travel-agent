import pytest


@pytest.fixture(autouse=True)
def _never_touch_the_real_database(tmp_path, monkeypatch):
    """Safety net: every test starts with DATABASE_PATH pointing at a throwaway file (fixtures may override it)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "default_test.db"))


@pytest.fixture(autouse=True)
def _gmail_off_by_default(monkeypatch):
    """A developer's real .env may enable Gmail; tests must never start the poller or touch a real mailbox."""
    monkeypatch.setenv("GMAIL_ENABLED", "false")
