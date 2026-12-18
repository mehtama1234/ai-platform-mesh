"""Tests for Per-Tenant FinOps, Token Metering, Spend Budget Guardrails & CSV/JSON Ledger Export."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig
from platform_mesh.finops import (
    LEDGER_CSV_COLUMNS,
    MODEL_PRICING_USD_PER_1M,
    compute_usage_cost,
    estimate_tokens,
    export_ledger_csv,
)

ALPHA_HEADERS = {"X-API-Key": "mesh-key-alpha-dev"}
CLINICAL_HEADERS = {"X-API-Key": "mesh-key-clinical-dev"}


def _make_embedded_client(tmp_path: Path) -> TestClient:
    cfg = MeshConfig.from_env()
    cfg.mesh_mode = "embedded"
    cfg.database_url = f"sqlite:///{tmp_path / 'finops_budgets.sqlite'}"
    app = create_app(config=cfg)
    return TestClient(app)


def test_token_estimator_and_cost_calculation_local_vs_external() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("   ") == 0
    assert estimate_tokens("Explain vLLM PagedAttention KV-cache blocks.") > 0

    assert MODEL_PRICING_USD_PER_1M["local_reference_engine"] == (0.0, 0.0)
    assert MODEL_PRICING_USD_PER_1M["ollama/local"] == (0.0, 0.0)
    assert MODEL_PRICING_USD_PER_1M["openai/gpt-4o-mini"][0] > 0.0

    prompt = "Explain how vLLM PagedAttention manages non-contiguous KV-cache memory blocks."
    reply = "PagedAttention partitions each sequence KV cache into fixed-size blocks mapped via a block table."

    local_usage = compute_usage_cost(prompt, reply, "local_reference_engine")
    assert local_usage["prompt_tokens"] > 0
    assert local_usage["completion_tokens"] > 0
    assert local_usage["total_tokens"] == (
        local_usage["prompt_tokens"] + local_usage["completion_tokens"]
    )
    assert local_usage["estimated_usd"] == 0.0
    assert "0.00" in local_usage["pricing_note"]

    openai_usage = compute_usage_cost(prompt, reply, "openai/gpt-4o-mini")
    assert openai_usage["total_tokens"] == local_usage["total_tokens"]
    assert openai_usage["estimated_usd"] > 0.0

    ext_prefixed = compute_usage_cost(prompt, reply, "live_external_model:anthropic/claude-3-5-haiku-latest")
    assert ext_prefixed["estimated_usd"] > openai_usage["estimated_usd"]

    gemini_usage = compute_usage_cost(prompt, reply, "live_external_model:gemini/gemini-2.0-flash")
    assert gemini_usage["estimated_usd"] > 0.0

    ollama_usage = compute_usage_cost(prompt, reply, "live_external_model:ollama/llama3.2")
    assert ollama_usage["estimated_usd"] == 0.0


def test_export_ledger_csv_rfc4180_columns() -> None:
    rows = [
        {
            "timestamp": "2026-05-01T12:00:00+00:00",
            "trace_id": "tr_abc123",
            "tenant_id": "tenant-alpha",
            "model_source": "local_reference_engine",
            "outcome": "GROUNDED",
            "prompt_tokens": 22,
            "completion_tokens": 48,
            "total_tokens": 70,
            "estimated_usd": 0.0,
        }
    ]
    csv_text = export_ledger_csv(rows)
    assert "\r\n" in csv_text
    parsed = list(csv.reader(io.StringIO(csv_text)))
    assert tuple(parsed[0]) == LEDGER_CSV_COLUMNS
    assert len(parsed) == 2
    assert parsed[1][1] == "tr_abc123"
    assert parsed[1][7] == "70"


def test_live_metering_after_execute_reflects_tokens_and_verified_answers(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        before = client.get("/v1/mesh/finops/summary", headers=ALPHA_HEADERS)
        assert before.status_code == 200
        assert before.json()["total_requests"] == 0
        assert before.json()["total_tokens"] == 0

        exec_resp = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={
                "prompt": "How does vLLM PagedAttention reduce KV-cache memory fragmentation?",
                "workflow": "rag",
            },
        )
        assert exec_resp.status_code == 200
        exec_body = exec_resp.json()
        assert exec_body["outcome"] == "GROUNDED"
        assert exec_body["usage"]["total_tokens"] > 0
        assert exec_body["usage"]["estimated_usd"] == 0.0

        after = client.get("/v1/mesh/finops/summary", headers=ALPHA_HEADERS)
        assert after.status_code == 200
        summary = after.json()
        assert summary["tenant_id"] == "tenant-alpha"
        assert summary["total_requests"] == 1
        assert summary["verified_answers"] == 1
        assert summary["total_tokens"] == exec_body["usage"]["total_tokens"]
        assert summary["total_spend_usd"] == 0.0
        assert summary["cost_per_verified_answer_usd"] == 0.0
        assert "local_reference_engine" in summary["by_model_source"]
        assert len(summary["recent_entries"]) == 1


def test_hard_token_budget_cap_blocks_with_429_and_increments_prometheus(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        # Run 1 request so total_tokens > 1
        r1 = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain OWASP LLM01 prompt injection defenses.", "workflow": "rag"},
        )
        assert r1.status_code == 200

        # Configure strict daily token cap = 1 with hard_enforce=True
        b_resp = client.post(
            "/v1/mesh/finops/budget",
            headers=ALPHA_HEADERS,
            json={
                "monthly_budget_usd": 25.0,
                "max_tokens_per_day": 1,
                "hard_enforce": True,
            },
        )
        assert b_resp.status_code == 200
        assert b_resp.json()["hard_enforce"] is True
        assert b_resp.json()["at_or_over_cap"] is True

        # Subsequent execute must be blocked with HTTP 429 + TENANT_BUDGET_EXCEEDED
        r2 = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain SQLite FTS5 bm25 ranking.", "workflow": "rag"},
        )
        assert r2.status_code == 429
        err_body = r2.json()
        assert err_body["code"] == "TENANT_BUDGET_EXCEEDED"
        assert "daily token cap" in err_body["detail"].lower()

        prom = client.get("/metrics")
        assert prom.status_code == 200
        assert 'platform_mesh_budget_blocks_total{reason="token_cap",tenant_id="tenant-alpha"} 1' in prom.text


def test_hard_spend_cap_blocks_execute_and_stream_with_429(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        b_resp = client.post(
            "/v1/mesh/finops/budget",
            headers=ALPHA_HEADERS,
            json={
                "monthly_budget_usd": 0.0,
                "max_tokens_per_day": 0,
                "hard_enforce": True,
            },
        )
        assert b_resp.status_code == 200
        assert b_resp.json()["at_or_over_cap"] is True

        r_exec = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain TLS 1.3 handshake.", "workflow": "rag"},
        )
        assert r_exec.status_code == 429
        assert r_exec.json()["code"] == "TENANT_BUDGET_EXCEEDED"

        r_stream = client.post(
            "/v1/mesh/execute/stream",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain TLS 1.3 handshake.", "workflow": "rag"},
        )
        assert r_stream.status_code == 429
        assert r_stream.json()["code"] == "TENANT_BUDGET_EXCEEDED"


def test_advisory_budget_does_not_block_when_hard_enforce_false(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain NIST AI RMF.", "workflow": "rag"},
        )
        client.post(
            "/v1/mesh/finops/budget",
            headers=ALPHA_HEADERS,
            json={
                "monthly_budget_usd": 25.0,
                "max_tokens_per_day": 1,
                "hard_enforce": False,
            },
        )
        r2 = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain RFC 9110 HTTP semantics.", "workflow": "rag"},
        )
        assert r2.status_code == 200


def test_tenant_isolation_of_finops_ledgers_and_budgets(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        # Execute under tenant-alpha and lock tenant-alpha budget
        r1 = client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain vLLM PagedAttention.", "workflow": "rag"},
        )
        assert r1.status_code == 200
        client.post(
            "/v1/mesh/finops/budget",
            headers=ALPHA_HEADERS,
            json={"monthly_budget_usd": 5.0, "max_tokens_per_day": 1, "hard_enforce": True},
        )

        # tenant-clinical must remain completely unaffected and have 0 entries
        clin_summary = client.get("/v1/mesh/finops/summary", headers=CLINICAL_HEADERS).json()
        assert clin_summary["tenant_id"] == "tenant-clinical"
        assert clin_summary["total_requests"] == 0
        assert clin_summary["total_tokens"] == 0
        assert clin_summary["budget_usd"] == 25.0
        assert clin_summary["hard_enforce"] is False

        r_clin = client.post(
            "/v1/mesh/execute",
            headers=CLINICAL_HEADERS,
            json={"prompt": "Explain OWASP LLM01 prompt injection.", "workflow": "rag"},
        )
        assert r_clin.status_code == 200

        # Confirm tenant-alpha export contains only tenant-alpha rows
        alpha_json = client.get(
            "/v1/mesh/finops/export?format=json", headers=ALPHA_HEADERS
        ).json()
        assert alpha_json["tenant_id"] == "tenant-alpha"
        assert alpha_json["count"] == 1
        assert all(row["tenant_id"] == "tenant-alpha" for row in alpha_json["entries"])


def test_finops_export_csv_and_json_endpoints(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain SQLite FTS5 bm25 ranking.", "workflow": "rag"},
        )

        csv_resp = client.get(
            "/v1/mesh/finops/export?format=csv&download=1", headers=ALPHA_HEADERS
        )
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        assert "attachment;" in csv_resp.headers["content-disposition"]
        rows = list(csv.reader(io.StringIO(csv_resp.text)))
        assert tuple(rows[0]) == LEDGER_CSV_COLUMNS
        assert len(rows) == 2
        assert rows[1][2] == "tenant-alpha"
        assert int(rows[1][7]) > 0

        json_resp = client.get("/v1/mesh/finops/export?format=json", headers=ALPHA_HEADERS)
        assert json_resp.status_code == 200
        payload = json_resp.json()
        assert payload["tenant_id"] == "tenant-alpha"
        assert payload["count"] == 1
        assert payload["entries"][0]["total_tokens"] == int(rows[1][7])


def test_prometheus_metrics_expose_finops_counters(tmp_path: Path) -> None:
    with _make_embedded_client(tmp_path) as client:
        client.post(
            "/v1/mesh/execute",
            headers=ALPHA_HEADERS,
            json={"prompt": "Explain vLLM PagedAttention.", "workflow": "rag"},
        )
        prom = client.get("/metrics")
        assert prom.status_code == 200
        text = prom.text
        assert "# HELP platform_mesh_tokens_total" in text
        assert "# HELP platform_mesh_spend_usd_total" in text
        assert "# HELP platform_mesh_budget_blocks_total" in text
        assert 'platform_mesh_tokens_total{model_source="local_reference_engine",tenant_id="tenant-alpha",token_type="prompt"}' in text
