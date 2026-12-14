from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from platform_mesh.auth import AuthContext
from platform_mesh.config import MeshConfig
from platform_mesh.metrics import MetricsRegistry
from platform_mesh.orchestrator import MeshOrchestrator
from platform_mesh.storage import MeshStore
from platform_mesh.tracing import TraceContext


def _make_orchestrator(
    tmp_path: Any,
    handler: Any,
) -> tuple[MeshOrchestrator, httpx.AsyncClient]:
    db_url = f"sqlite:///{(tmp_path / 'mesh.sqlite').as_posix()}"
    cfg = MeshConfig(
        database_url=db_url,
        semantic_url="http://semantic-trust-plane.local",
        max_retries=0,
        retry_backoff_seconds=0.0,
    )
    store = MeshStore(cfg.database_url, cfg.migrations_dir)
    metrics = MetricsRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    orch = MeshOrchestrator(cfg, metrics, store, client=client)
    return orch, client


def _auth(tenant_id: str = "org-us") -> AuthContext:
    return AuthContext(
        tenant_id=tenant_id,
        display_name="US Enterprise",
        tier="enterprise",
        auth_method="api_key",
        subject="alice",
        allowed_workflows=("rag", "semantic"),
        rate_limit_rpm=120,
    )


def _trace() -> TraceContext:
    return TraceContext(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="00f067aa0ba902b7",
        request_id="req-v8-sdk-1",
    )


@pytest.mark.asyncio
async def test_orchestrator_uses_async_trustplane_client_with_traceparent_and_tenant(
    tmp_path: Any,
) -> None:
    seen_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        if request.url.path == "/v1/federated/query":
            return httpx.Response(
                200,
                json={
                    "status": "VERIFIED",
                    "concept_ids": ["concept.net_revenue"],
                    "rows": [{"org_id": "org-us", "net_revenue": 42.6}],
                    "row_count": 1,
                    "receipt_hash": "rcpt-remote-1",
                    "merkle_root": "a" * 64,
                },
            )
        return httpx.Response(404, json={"detail": "not_found"})

    orch, ext_client = _make_orchestrator(tmp_path, _handler)
    try:
        stp_client = orch._get_trustplane_client()
        assert stp_client.__class__.__name__ == "AsyncTrustPlaneClient"
        assert stp_client._client is ext_client

        status_code, body = await orch.run_federated_query(
            auth=_auth("org-us"),
            trace=_trace(),
            payload={
                "sub_queries": [{"concept_id": "concept.net_revenue", "dialect": "sqlite"}],
                "join_keys": ["org_id"],
                "org_id": "org-us",
            },
        )
        assert status_code == 200
        assert body["mode"] == "remote"
        assert body["mesh_tenant_id"] == "org-us"
        assert body["traceparent"] == _trace().traceparent
        assert len(seen_headers) == 1
        assert seen_headers[0]["traceparent"] == _trace().traceparent
        assert seen_headers[0]["x-tenant-id"] == "org-us"

        await orch.aclose()
        assert ext_client.is_closed is False
    finally:
        await ext_client.aclose()


@pytest.mark.asyncio
async def test_orchestrator_passes_through_lt_500_trustplane_error_and_falls_back_on_5xx(
    tmp_path: Any,
) -> None:
    mode = "403"

    def _handler(request: httpx.Request) -> httpx.Response:
        if mode == "403":
            return httpx.Response(
                403,
                json={"detail": "CROSS_TENANT_FORBIDDEN: tenant mismatch", "status": "DENIED"},
            )
        if mode == "503":
            return httpx.Response(503, json={"detail": "upstream_unavailable"})
        raise httpx.ConnectError("connection refused", request=request)

    orch, ext_client = _make_orchestrator(tmp_path, _handler)
    try:
        payload = {
            "sub_queries": [{"concept_id": "concept.net_revenue", "dialect": "sqlite"}],
            "join_keys": ["org_id"],
            "org_id": "org-us",
        }

        # 1. HTTP 403 (<500 and not 404/501) passes through without falling back
        sc_403, body_403 = await orch.run_federated_query(
            auth=_auth("org-us"),
            trace=_trace(),
            payload=payload,
        )
        assert sc_403 == 403
        assert body_403["mode"] == "remote"
        assert "CROSS_TENANT_FORBIDDEN" in body_403["detail"]

        # 2. HTTP 503 triggers local_fallback cleanly
        mode = "503"
        sc_503, body_503 = await orch.run_federated_query(
            auth=_auth("org-us"),
            trace=_trace(),
            payload=payload,
        )
        assert sc_503 == 200
        assert body_503["mode"] == "local_fallback"

        # 3. ConnectError triggers local_fallback cleanly
        mode = "connect_err"
        sc_conn, body_conn = await orch.run_federated_query(
            auth=_auth("org-us"),
            trace=_trace(),
            payload=payload,
        )
        assert sc_conn == 200
        assert body_conn["mode"] == "local_fallback"
    finally:
        await orch.aclose()
        await ext_client.aclose()


@pytest.mark.asyncio
async def test_orchestrator_stream_govern_remote_sse_and_local_fallback(
    tmp_path: Any,
) -> None:
    remote_mode = "sse"
    seen_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        if remote_mode == "sse" and request.url.path == "/v1/stream/govern":
            sse_body = (
                'event: stream_started\n'
                'data: {"stream_id":"STRM-REM-1","stream_type":"token","execution_boundary":"read_only"}\n\n'
                'event: chunk\n'
                'data: {"seq":0,"kind":"token","action":"REDACTED","sanitized_content":"[REDACTED_EMAIL]","pii_redactions_count":1}\n\n'
                'event: receipt_checkpoint\n'
                'data: {"stream_id":"STRM-REM-1","status":"COMPLETED","chunk_count":1,"zero_raw_pii":true}\n\n'
            )
            return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})
        return httpx.Response(503, json={"detail": "stream_unavailable"})

    orch, ext_client = _make_orchestrator(tmp_path, _handler)
    try:
        # 1. Remote SSE stream via AsyncTrustPlaneClient.astream_govern
        remote_events = [
            ev
            async for ev in orch.stream_govern_events(
                auth=_auth("org-us"),
                trace=_trace(),
                payload={
                    "stream_type": "token",
                    "concept_id": "concept.net_revenue",
                    "chunks": ["Reach alice@acme.com"],
                },
            )
        ]
        names = [name for name, _ in remote_events]
        assert "trace_started" in names
        assert "stream_started" in names
        assert "chunk" in names
        assert "receipt_checkpoint" in names
        assert seen_headers[0]["x-tenant-id"] == "org-us"
        assert seen_headers[0]["traceparent"] == _trace().traceparent

        # 2. 503 triggers local StreamingSemanticGuard fallback
        remote_mode = "503"
        fb_events = [
            ev
            async for ev in orch.stream_govern_events(
                auth=_auth("org-us"),
                trace=_trace(),
                payload={
                    "stream_type": "token",
                    "concept_id": "concept.net_revenue",
                    "chunks": ["Reach alice@acme.com"],
                },
            )
        ]
        fb_names = [name for name, _ in fb_events]
        assert "chunk" in fb_names
        assert "receipt_checkpoint" in fb_names
        fb_receipt = dict(fb_events)["receipt_checkpoint"]
        assert fb_receipt["mode"] == "local_fallback"
        assert fb_receipt["zero_raw_pii"] is True
    finally:
        await orch.aclose()
        await ext_client.aclose()
