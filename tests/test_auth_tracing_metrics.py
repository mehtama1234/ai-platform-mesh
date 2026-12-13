"""Unit tests for multi-tenant auth, rate limiting, W3C tracing, and Prometheus metrics."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from platform_mesh.auth import SlidingWindowRateLimiter, TenantAuthenticator
from platform_mesh.config import TenantPolicy
from platform_mesh.metrics import MetricsRegistry
from platform_mesh.tracing import StructuredJsonLogger, parse_or_create_trace


def _sample_tenants() -> dict[str, TenantPolicy]:
    return {
        "t-alpha": TenantPolicy(
            tenant_id="t-alpha",
            display_name="Alpha",
            api_key="alpha-secret-key",
            tier="enterprise",
            rate_limit_rpm=2,
            allowed_workflows=("rag", "clinical", "chat", "flywheel"),
        ),
        "t-limited": TenantPolicy(
            tenant_id="t-limited",
            display_name="Limited",
            api_key="limited-secret-key",
            tier="standard",
            rate_limit_rpm=5,
            allowed_workflows=("rag",),
        ),
    }


def test_api_key_authentication_and_rejection() -> None:
    auth = TenantAuthenticator(_sample_tenants(), jwt_secret="unit-test-secret")
    ctx, remaining = auth.authenticate(x_api_key="alpha-secret-key", workflow="rag")
    assert ctx.tenant_id == "t-alpha"
    assert ctx.auth_method == "api_key"
    assert remaining == 1

    with pytest.raises(HTTPException) as exc_missing:
        auth.authenticate()
    assert exc_missing.value.status_code == 401

    with pytest.raises(HTTPException) as exc_bad:
        auth.authenticate(x_api_key="wrong-key")
    assert exc_bad.value.status_code == 401


def test_jwt_issue_verify_tamper_and_expiry() -> None:
    auth = TenantAuthenticator(_sample_tenants(), jwt_secret="unit-test-secret")
    token, payload = auth.issue_jwt("alpha-secret-key", subject="worker-1", ttl_seconds=120)
    assert payload["tenant_id"] == "t-alpha"

    ctx, _ = auth.authenticate(authorization=f"Bearer {token}", workflow="clinical")
    assert ctx.tenant_id == "t-alpha"
    assert ctx.auth_method == "jwt"
    assert ctx.subject == "worker-1"

    # Tampered signature must fail with 401
    tampered = token[:-4] + ("aaaa" if not token.endswith("aaaa") else "bbbb")
    with pytest.raises(HTTPException) as exc_tamper:
        auth.verify_jwt(tampered)
    assert exc_tamper.value.status_code == 401

    # Expired token must fail with 401
    expired_token, _ = auth.issue_jwt("alpha-secret-key", ttl_seconds=-10)
    with pytest.raises(HTTPException) as exc_exp:
        auth.verify_jwt(expired_token)
    assert exc_exp.value.status_code == 401


def test_workflow_authorization_enforces_403() -> None:
    auth = TenantAuthenticator(_sample_tenants(), jwt_secret="unit-test-secret")
    with pytest.raises(HTTPException) as exc:
        auth.authenticate(x_api_key="limited-secret-key", workflow="clinical")
    assert exc.value.status_code == 403


def test_per_tenant_sliding_window_rate_limiter() -> None:
    limiter = SlidingWindowRateLimiter(window_seconds=60.0)
    # A fixed clock: with t0 = time.monotonic(), (t0 + 61) - 60 can round below t0 + 1, so the
    # boundary entry sometimes survived and the last check flaked. Integers are exact.
    t0 = 1_000.0
    assert limiter.check_and_record("t-alpha", 2, now=t0) == (True, 1)
    assert limiter.check_and_record("t-alpha", 2, now=t0 + 1) == (True, 0)
    assert limiter.check_and_record("t-alpha", 2, now=t0 + 2) == (False, 0)
    # Different tenant is isolated
    assert limiter.check_and_record("t-other", 2, now=t0 + 2) == (True, 1)
    # After 60s window expires, requests are allowed again
    assert limiter.check_and_record("t-alpha", 2, now=t0 + 61) == (True, 1)


def test_authenticator_returns_429_when_rate_limited() -> None:
    auth = TenantAuthenticator(_sample_tenants(), jwt_secret="unit-test-secret")
    auth.authenticate(x_api_key="alpha-secret-key")
    auth.authenticate(x_api_key="alpha-secret-key")
    with pytest.raises(HTTPException) as exc:
        auth.authenticate(x_api_key="alpha-secret-key")
    assert exc.value.status_code == 429


def test_w3c_traceparent_parse_generate_and_child_span() -> None:
    incoming = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = parse_or_create_trace(traceparent=incoming, request_id="req-123")
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.parent_span_id == "00f067aa0ba902b7"
    assert ctx.span_id != "00f067aa0ba902b7"
    assert ctx.request_id == "req-123"
    assert ctx.traceparent.startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")

    child = ctx.child_span()
    assert child.trace_id == ctx.trace_id
    assert child.parent_span_id == ctx.span_id
    headers = child.propagation_headers("tenant-alpha")
    assert headers["traceparent"] == child.traceparent
    assert headers["X-Request-ID"] == "req-123"
    assert headers["X-Platform-Tenant"] == "tenant-alpha"

    # Invalid traceparent falls back cleanly to a fresh trace
    fresh = parse_or_create_trace(traceparent="not-a-valid-header")
    assert len(fresh.trace_id) == 32
    assert len(fresh.span_id) == 16


def test_structured_json_logger_includes_required_fields() -> None:
    logger = StructuredJsonLogger(name="platform_mesh_test")
    line = logger.emit(
        event="hop_complete",
        trace_id="a" * 32,
        span_id="b" * 16,
        tenant_id="tenant-alpha",
        hop="vericite-rag",
        extra={"latency_ms": 12.5},
    )
    parsed = json.loads(line)
    assert parsed["trace_id"] == "a" * 32
    assert parsed["span_id"] == "b" * 16
    assert parsed["tenant_id"] == "tenant-alpha"
    assert parsed["hop"] == "vericite-rag"
    assert parsed["latency_ms"] == 12.5


def test_prometheus_metrics_registry_renders_valid_text_format() -> None:
    reg = MetricsRegistry(buckets=(0.05, 0.5))
    reg.record_request(tenant_id="t1", workflow="rag", outcome="GROUNDED", status_code=200)
    reg.observe_latency("vericite-rag", "t1", 0.02)
    reg.observe_latency("vericite-rag", "t1", 0.25)
    reg.record_firewall_block("t1", "direct_injection")
    reg.record_failover("t1", "sglang-secondary")
    reg.record_abstention("t1", "vericite-rag")
    reg.record_audit_event("t1", "clinical_triage")
    reg.record_flywheel_run("t1", "completed")

    text = reg.render_prometheus()
    assert "# TYPE platform_mesh_requests_total counter" in text
    assert "# TYPE platform_mesh_hop_latency_seconds histogram" in text
    assert 'platform_mesh_hop_latency_seconds_bucket{hop="vericite-rag",le="0.05",tenant_id="t1"} 1' in text
    assert 'platform_mesh_hop_latency_seconds_bucket{hop="vericite-rag",le="0.5",tenant_id="t1"} 2' in text
    assert 'platform_mesh_hop_latency_seconds_bucket{hop="vericite-rag",le="+Inf",tenant_id="t1"} 2' in text
    assert 'platform_mesh_hop_latency_seconds_count{hop="vericite-rag",tenant_id="t1"} 2' in text
    assert "platform_mesh_firewall_blocks_total" in text
    assert "platform_mesh_failovers_total" in text
    assert "platform_mesh_abstentions_total" in text
    assert "platform_mesh_audit_events_total" in text
    assert "platform_mesh_flywheel_runs_total" in text
