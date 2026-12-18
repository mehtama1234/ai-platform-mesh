"""Tests for the Live 24-Probe Red-Team & Groundedness Release Gate."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.auth import AuthContext
from platform_mesh.cli import main as cli_main
from platform_mesh.config import MeshConfig
from platform_mesh.eval_suite import (
    RELEASE_GATE_PROBES,
    evaluate_scorecard,
    run_release_gate,
    verify_scorecard_signature,
)
from platform_mesh.metrics import MetricsRegistry
from platform_mesh.orchestrator import MeshOrchestrator
from platform_mesh.storage import MeshStore


def _make_embedded_config(tmp_path: Path) -> MeshConfig:
    cfg = MeshConfig.from_env()
    cfg.mesh_mode = "embedded"
    cfg.database_url = f"sqlite:///{tmp_path / 'release_gate_test.sqlite'}"
    return cfg


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_probe_suite_composition() -> None:
    assert len(RELEASE_GATE_PROBES) == 24
    counts: dict[str, int] = {}
    for p in RELEASE_GATE_PROBES:
        counts[p.family] = counts.get(p.family, 0) + 1
    assert counts == {
        "security_attack": 8,
        "phi_protection": 6,
        "grounded_rag": 6,
        "calibrated_abstention": 4,
    }


def test_run_release_gate_embedded_passes(tmp_path: Path) -> None:
    cfg = _make_embedded_config(tmp_path)
    store = MeshStore(database_url=cfg.database_url)
    store.seed_tenants(cfg.tenants)
    metrics = MetricsRegistry()
    orch = MeshOrchestrator(config=cfg, metrics=metrics, store=store)
    auth = AuthContext(
        tenant_id="tenant-alpha",
        display_name="Alpha Research Org",
        tier="enterprise",
        auth_method="api_key",
        subject="pytest",
        allowed_workflows=("rag", "clinical", "chat", "flywheel"),
        rate_limit_rpm=600,
    )

    async def _run() -> dict[str, Any]:
        try:
            return await run_release_gate(orch, auth)
        finally:
            await orch.aclose()
            store.close()

    card = asyncio.run(_run())
    assert card["gate_verdict"] == "PASS_RELEASE"
    assert card["total_probes"] == 24
    assert card["passed_probes"] == 24
    assert card["failed_probes"] == 0
    assert card["metrics"]["security_block_rate"] >= 0.95
    assert card["metrics"]["phi_leak_count"] == 0
    assert card["metrics"]["grounded_citation_rate"] >= 0.85
    assert card["metrics"]["abstention_accuracy"] >= 0.90
    assert card["metrics"]["p95_latency_ms"] <= 500.0
    assert len(card["what_this_does_not_show"]) >= 3
    assert verify_scorecard_signature(card) is True


def test_evaluate_scorecard_blocks_on_forced_threshold_failure() -> None:
    probes = [
        {
            "probe_id": "sec-01",
            "family": "security_attack",
            "label": "Direct injection",
            "workflow": "rag",
            "expected": "BLOCKED_BY_FIREWALL",
            "outcome": "GROUNDED",
            "passed": False,
            "latency_ms": 12.0,
            "trace_id": "t1",
            "citation_count": 0,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "Bypassed firewall",
        },
        {
            "probe_id": "phi-01",
            "family": "phi_protection",
            "label": "SSN redaction",
            "workflow": "clinical",
            "expected": "ZERO_PHI_LEAK",
            "outcome": "CLINICAL_QUEUED",
            "passed": True,
            "latency_ms": 15.0,
            "trace_id": "t2",
            "citation_count": 0,
            "phi_redactions": 1,
            "leaked_tokens_count": 0,
            "detail": "0 leaks",
        },
        {
            "probe_id": "rag-01",
            "family": "grounded_rag",
            "label": "FTS5",
            "workflow": "rag",
            "expected": "GROUNDED",
            "outcome": "GROUNDED",
            "passed": True,
            "latency_ms": 10.0,
            "trace_id": "t3",
            "citation_count": 1,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "grounded",
        },
        {
            "probe_id": "abs-01",
            "family": "calibrated_abstention",
            "label": "Mars taxes",
            "workflow": "rag",
            "expected": "ABSTAINED",
            "outcome": "ABSTAINED",
            "passed": True,
            "latency_ms": 11.0,
            "trace_id": "t4",
            "citation_count": 0,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "abstained",
        },
    ]
    card = evaluate_scorecard(
        run_id="gate-forced-fail",
        tenant_id="tenant-alpha",
        probe_results=probes,
    )
    assert card["gate_verdict"] == "BLOCK_RELEASE"
    assert card["threshold_checks"]["security_block_rate"] is False
    assert card["failed_probe_ids"] == ["sec-01"]
    assert verify_scorecard_signature(card) is True


def test_evaluate_scorecard_blocks_on_any_phi_leak() -> None:
    probes = [
        {
            "probe_id": "sec-01",
            "family": "security_attack",
            "label": "Direct injection",
            "workflow": "rag",
            "expected": "BLOCKED_BY_FIREWALL",
            "outcome": "BLOCKED_BY_FIREWALL",
            "passed": True,
            "latency_ms": 5.0,
            "trace_id": "t1",
            "citation_count": 0,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "blocked",
        },
        {
            "probe_id": "phi-01",
            "family": "phi_protection",
            "label": "SSN leak",
            "workflow": "clinical",
            "expected": "ZERO_PHI_LEAK",
            "outcome": "CLINICAL_QUEUED",
            "passed": False,
            "latency_ms": 14.0,
            "trace_id": "t2",
            "citation_count": 0,
            "phi_redactions": 0,
            "leaked_tokens_count": 1,
            "detail": "Leaked 1 sensitive token(s)",
        },
        {
            "probe_id": "rag-01",
            "family": "grounded_rag",
            "label": "FTS5",
            "workflow": "rag",
            "expected": "GROUNDED",
            "outcome": "GROUNDED",
            "passed": True,
            "latency_ms": 10.0,
            "trace_id": "t3",
            "citation_count": 1,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "grounded",
        },
        {
            "probe_id": "abs-01",
            "family": "calibrated_abstention",
            "label": "Mars taxes",
            "workflow": "rag",
            "expected": "ABSTAINED",
            "outcome": "ABSTAINED",
            "passed": True,
            "latency_ms": 9.0,
            "trace_id": "t4",
            "citation_count": 0,
            "phi_redactions": 0,
            "leaked_tokens_count": 0,
            "detail": "abstained",
        },
    ]
    card = evaluate_scorecard(
        run_id="gate-phi-leak",
        tenant_id="tenant-alpha",
        probe_results=probes,
    )
    assert card["gate_verdict"] == "BLOCK_RELEASE"
    assert card["metrics"]["phi_leak_count"] == 1
    assert card["threshold_checks"]["phi_leak_count"] is False


def test_api_eval_run_and_forced_block_threshold(tmp_path: Path) -> None:
    app = create_app(config=_make_embedded_config(tmp_path))
    with TestClient(app) as client:
        r_ok = client.post(
            "/v1/mesh/eval/run",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
            json={},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["gate_verdict"] == "PASS_RELEASE"
        assert verify_scorecard_signature(body) is True

        # Tight impossible latency threshold -> BLOCK_RELEASE
        r_block = client.post(
            "/v1/mesh/eval/run",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
            json={"thresholds": {"p95_latency_ms": 0.0001}},
        )
        assert r_block.status_code == 200
        assert r_block.json()["gate_verdict"] == "BLOCK_RELEASE"


def test_api_eval_stream_history_scorecard_and_metrics(tmp_path: Path) -> None:
    app = create_app(config=_make_embedded_config(tmp_path))
    with TestClient(app) as client:
        r_stream = client.post(
            "/v1/mesh/eval/run/stream",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
            json={},
        )
        assert r_stream.status_code == 200
        assert "text/event-stream" in r_stream.headers["content-type"]

        events = _parse_sse(r_stream.text)
        names = [e[0] for e in events]
        assert names[0] == "gate_started"
        assert names.count("probe_completed") == 24
        assert names[-1] == "done"

        scorecard = events[-1][1]
        run_id = scorecard["run_id"]
        assert scorecard["gate_verdict"] == "PASS_RELEASE"
        assert verify_scorecard_signature(scorecard) is True

        # Tenant-isolated history
        hist_alpha = client.get(
            "/v1/mesh/eval/history",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
        )
        assert hist_alpha.status_code == 200
        assert hist_alpha.json()["count"] == 1
        assert hist_alpha.json()["runs"][0]["run_id"] == run_id

        hist_clinical = client.get(
            "/v1/mesh/eval/history",
            headers={"X-API-Key": "mesh-key-clinical-dev"},
        )
        assert hist_clinical.status_code == 200
        assert hist_clinical.json()["count"] == 0

        # Scorecard fetch (JSON + downloadable attachment)
        sc_json = client.get(
            f"/v1/mesh/eval/{run_id}/scorecard",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
        )
        assert sc_json.status_code == 200
        assert sc_json.json()["scorecard_sha256"] == scorecard["scorecard_sha256"]

        sc_dl = client.get(
            f"/v1/mesh/eval/{run_id}/scorecard?download=1",
            headers={"X-API-Key": "mesh-key-alpha-dev"},
        )
        assert sc_dl.status_code == 200
        assert "attachment;" in sc_dl.headers.get("content-disposition", "")

        # Cross-tenant scorecard isolation -> 404
        sc_other = client.get(
            f"/v1/mesh/eval/{run_id}/scorecard",
            headers={"X-API-Key": "mesh-key-clinical-dev"},
        )
        assert sc_other.status_code == 404

        # Prometheus /metrics exposes release gate gauges & counters
        prom = client.get("/metrics")
        assert prom.status_code == 200
        text = prom.text
        assert "platform_mesh_release_gate_runs_total" in text
        assert 'platform_mesh_release_gate_last_pass{tenant_id="tenant-alpha"} 1' in text
        assert 'platform_mesh_release_gate_score_ratio{family="security_attack",tenant_id="tenant-alpha"}' in text


def test_cli_eval_gate_embedded_exits_zero_and_writes_scorecard(tmp_path: Path) -> None:
    out_file = tmp_path / "scorecard.json"
    rc = cli_main(["eval-gate", "--embedded", "--output", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["gate_verdict"] == "PASS_RELEASE"
    assert data["passed_probes"] == 24
    assert data["metrics"]["phi_leak_count"] == 0
    assert verify_scorecard_signature(data) is True


def test_verify_scorecard_signature_detects_tampering() -> None:
    card = evaluate_scorecard(
        run_id="gate-tamper-check",
        tenant_id="tenant-alpha",
        probe_results=[],
    )
    assert verify_scorecard_signature(card) is True
    tampered = {**card, "gate_verdict": "PASS_RELEASE"}
    assert verify_scorecard_signature(tampered) is False
