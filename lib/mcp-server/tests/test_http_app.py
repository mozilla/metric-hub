"""Tests for the HTTP app built by build_http_app."""

import pytest
from starlette.testclient import TestClient

from metric_hub_mcp.server import build_http_app

STREAM_ACCEPT = "application/json, text/event-stream"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "0.0.1"},
    },
}


@pytest.fixture
def client():
    # Entering the client runs the app lifespan, which starts the session manager.
    with TestClient(build_http_app()) as c:
        yield c


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/mcp/"),
        ("HEAD", "/mcp/"),
        ("DELETE", "/mcp/"),
        # Starlette redirects /mcp to /mcp/, and the redirected request must also be refused.
        ("GET", "/mcp"),
    ],
)
def test_non_post_on_mcp_returns_405(client, method, path):
    response = client.request(
        method, path, headers={"Accept": "text/event-stream", "Origin": "https://claude.ai"}
    )
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    # Browser clients can only read the 405 if it carries the CORS headers.
    assert response.headers["access-control-allow-origin"] == "*"


def test_post_initialize_still_works(client):
    response = client.post("/mcp/", json=INITIALIZE, headers={"Accept": STREAM_ACCEPT})
    assert response.status_code == 200
    assert '"serverInfo"' in response.text
    assert "metric-hub" in response.text


def test_post_tools_list_still_works(client):
    request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    response = client.post(
        "/mcp/",
        json=request,
        headers={"Accept": STREAM_ACCEPT, "MCP-Protocol-Version": "2025-06-18"},
    )
    assert response.status_code == 200
    assert "get_metric" in response.text


def test_cors_preflight_on_mcp_still_works(client):
    response = client.options(
        "/mcp/",
        headers={
            "Origin": "https://claude.ai",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type, mcp-protocol-version",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
