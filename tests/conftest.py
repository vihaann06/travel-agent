import pytest


@pytest.fixture(autouse=True)
def _never_touch_the_real_database(tmp_path, monkeypatch):
    """Safety net: every test starts with DATABASE_PATH pointing at a throwaway file (fixtures may override it)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "default_test.db"))
