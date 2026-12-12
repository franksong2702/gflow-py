"""Keep mock activity out of developers' usage history."""
import pytest


@pytest.fixture(autouse=True)
def disable_usage_history(monkeypatch):
    monkeypatch.setenv("GFLOW_STATS", "0")
    for name in ("GFLOW_KEEPALIVE", "GFLOW_AUTO_RECOVER", "GFLOW_DISABLE_AUTO_RENEW"):
        monkeypatch.delenv(name, raising=False)
