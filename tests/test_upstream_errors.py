"""A hop service that cannot be reached returns 503 (or 502) with a clear body, not a bare 500."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

KEY = {"X-API-Key": "mesh-key-alpha-dev"}


def _client(tmp_path: Path, handler) -> TestClient:
    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'upstream.sqlite'}",
        request_timeout_seconds=1.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TestClient(create_app(config=cfg, http_client=http), raise_server_exceptions=False)


def test_unreachable_hop_returns_503_with_service_name(tmp_path: Path) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed", request=request)

    client = _client(tmp_path, refuse)
    res = client.post("/v1/mesh/execute", headers=KEY, json={"prompt": "hello", "workflow": "chat"})
    assert res.status_code == 503
    body = res.json()
    assert body["error"] == "upstream_unavailable"
    assert body["service"] == "trustplane-firewall"
    assert "could not be reached" in body["detail"]


def test_other_upstream_transport_error_returns_502(tmp_path: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed connection", request=request)

    client = _client(tmp_path, broken)
    res = client.post("/v1/mesh/execute", headers=KEY, json={"prompt": "hello", "workflow": "chat"})
    assert res.status_code == 502
    assert res.json()["error"] == "upstream_error"
    assert res.json()["service"] == "trustplane-firewall"
