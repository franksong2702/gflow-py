"""Keep mock activity out of developers' usage history."""
import pytest


@pytest.fixture(autouse=True)
def disable_usage_history(monkeypatch):
    monkeypatch.setenv("GFLOW_STATS", "0")
