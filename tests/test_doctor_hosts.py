"""Offline diagnostics for a public Host forwarded to a loopback HTTP listener."""

import json

import pytest
from click.testing import CliRunner

from gflow.cli.main import cli

OAUTH = "GFLOW_MCP_OAUTH_BASE_URL"
PUBLIC = "GFLOW_MCP_PUBLIC_URL"
ALLOWED = "FASTMCP_HTTP_ALLOWED_HOSTS"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in (OAUTH, PUBLIC, ALLOWED):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "empty"))


@pytest.fixture
def guarded_fastmcp(monkeypatch):
    """Exercise Host allowlist diagnostics even on the FastMCP 3 dependency floor."""
    monkeypatch.setattr("gflow._hostcheck._fastmcp_version", lambda: "4.0.0")


def doctor():
    return CliRunner().invoke(cli, ["--json", "doctor", "--mcp-hosts"])


def test_no_service_environment_is_inconclusive():
    result = doctor()
    assert result.exit_code == 2
    assert json.loads(result.output)["mcp_host_status"] == "not_configured"


def test_offline_does_not_check_cookies(guarded_fastmcp, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("host-only check must not inspect the Flow account")

    monkeypatch.setattr("gflow.cli.session.doctor_check", unexpected)
    monkeypatch.setenv(OAUTH, "https://node.example:8443")
    result = doctor()
    assert result.exit_code == 2
    assert "421" in json.loads(result.output)["mcp_host_hint"]
    assert ALLOWED in result.output


def test_both_origins_checked(guarded_fastmcp, monkeypatch):
    monkeypatch.setenv(OAUTH, "https://node.example:8443")
    monkeypatch.setenv(PUBLIC, "https://files.example")
    monkeypatch.setenv(ALLOWED, '["node.example"]')
    report = json.loads(doctor().output)
    assert report["mcp_host_missing"] == ["files.example"]
    monkeypatch.setenv(ALLOWED, '["node.example","files.example"]')
    assert doctor().exit_code == 0


@pytest.mark.parametrize("bad", ["not-json", '"secret-value"', '[123]', '["https://secret-value/path"]'])
def test_invalid_settings_do_not_echo_values(guarded_fastmcp, monkeypatch, bad):
    monkeypatch.setenv(PUBLIC, "https://node.example")
    monkeypatch.setenv(ALLOWED, bad)
    result = doctor()
    assert result.exit_code == 2
    assert json.loads(result.output)["mcp_host_status"] == "invalid"
    assert "secret-value" not in result.output


def test_invalid_origin_does_not_echo_credentials(monkeypatch):
    monkeypatch.setenv(OAUTH, "https://user:secret-value@node.example")
    result = doctor()
    assert result.exit_code == 2
    assert json.loads(result.output)["mcp_host_status"] == "invalid"
    assert "secret-value" not in result.output


def test_regular_doctor_is_advisory(guarded_fastmcp, monkeypatch):
    monkeypatch.setattr("gflow.cli.session.doctor_check", lambda *a, **kw: {"cookies_valid": False})
    run = lambda: CliRunner().invoke(cli, ["--json", "doctor"])
    assert "mcp_host_status" not in json.loads(run().output)
    monkeypatch.setenv(PUBLIC, "https://node.example")
    result = run()
    assert result.exit_code == 0
    assert json.loads(result.output)["mcp_host_status"] == "missing"


@pytest.mark.parametrize("entry,expected", [
    ("localhost", 421), ("other.example", 421), ("node.example", 204),
    ("NODE.EXAMPLE:9443", 204), ("node.example:8443", 204),
])
async def test_matches_fastmcp_middleware(monkeypatch, entry, expected):
    from fastmcp.server import http
    from starlette.responses import Response
    from httpx import ASGITransport, AsyncClient

    if not hasattr(http, "HostOriginGuardMiddleware"):
        monkeypatch.setenv(OAUTH, "https://node.example:8443")
        monkeypatch.setenv(ALLOWED, json.dumps([entry]))
        result = doctor()
        assert result.exit_code == 0
        assert json.loads(result.output)["mcp_host_status"] == "no_host_guard"
        return
    guard = http.HostOriginGuardMiddleware(Response(status_code=204), allowed_hosts=[entry])
    async with AsyncClient(transport=ASGITransport(app=guard), base_url="http://127.0.0.1:9421") as client:
        response = await client.get("/mcp", headers={"Host": "node.example:8443"})
    assert response.status_code == expected
    monkeypatch.setenv(OAUTH, "https://node.example:8443")
    monkeypatch.setenv(ALLOWED, json.dumps([entry]))
    assert doctor().exit_code == (0 if expected == 204 else 2)


@pytest.mark.parametrize("url", ["https://localhost:9421", "https://127.0.0.1", "https://[::1]:9421"])
def test_default_loopback_hosts(monkeypatch, url):
    monkeypatch.setenv(PUBLIC, url)
    assert doctor().exit_code == 0


@pytest.mark.parametrize(("installed", "status", "code"), [("3.0.0", "no_host_guard", 0), ("4.0.0", "missing", 2)])
def test_fastmcp_without_host_guard_is_not_reported_missing(monkeypatch, installed, status, code):
    monkeypatch.setattr("gflow._hostcheck._fastmcp_version", lambda: installed)
    monkeypatch.setenv(OAUTH, "https://node.example:8443")
    result = doctor()
    assert result.exit_code == code
    report = json.loads(result.output)
    assert report["mcp_host_status"] == status
    if status == "no_host_guard":
        assert report["fastmcp_version"] == "3.0.0" and "421" in report["mcp_host_hint"]

