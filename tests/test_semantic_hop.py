"""Integration tests for Hop 6 (Semantic Trust Plane) inside AI Platform Mesh."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

_SEMANTIC_REPO = Path(__file__).resolve().parents[2] / "semantic-trust-plane"


def _build_semantic_transport() -> httpx.AsyncBaseTransport:
    """Use the real sibling semantic-trust-plane FastAPI app when available, else mock."""
    if (_SEMANTIC_REPO / "src" / "semantic_trust_plane").exists():
        if str(_SEMANTIC_REPO / "src") not in sys.path:
            sys.path.insert(0, str(_SEMANTIC_REPO / "src"))
        from semantic_trust_plane.api import create_app as create_semantic_app

        return httpx.ASGITransport(app=create_semantic_app(_SEMANTIC_REPO))

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/v1/verify"):
            return httpx.Response(200, json={"all_verified": True, "checks": []})
        if url.endswith("/v1/eval"):
            return httpx.Response(200, json={"passed": True, "red_team_blocked": 6, "red_team_total": 6})
        if url.endswith("/v1/query"):
            payload = json.loads(request.content)
            if payload.get("filters", {}).get("org_id") == "org-eu":
                return httpx.Response(200, json={"status": "DENIED", "attestation_verified": False, "rows": []})
            return httpx.Response(
                200,
                json={
                    "status": "VERIFIED",
                    "attestation_verified": True,
                    "rows": [
                        {"customer_segment": "Enterprise", "net_revenue": 2_500_000.0},
                        {"customer_segment": "SMB", "net_revenue": 1_700_000.0},
                    ],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    return httpx.MockTransport(_mock_handler)


def test_mesh_hop6_semantic_trust_plane_end_to_end(tmp_path: Path) -> None:
    transport = _build_semantic_transport()
    async_client = httpx.AsyncClient(transport=transport, base_url="http://semantic.local")

    cfg = MeshConfig(
        semantic_url="http://semantic.local",
        database_url=f"sqlite:///{tmp_path / 'mesh_semantic.sqlite'}",
    )
    mesh_app = create_app(config=cfg, http_client=async_client)
    client = TestClient(mesh_app)
    headers = {"X-API-Key": "mesh-key-alpha-dev"}

    # 1. Verify OKF <-> Apache Ossie SHA-256 attestations through the mesh
    v = client.get("/v1/mesh/semantic/verify", headers=headers)
    assert v.status_code == 200
    assert v.json()["all_verified"] is True
    assert v.json()["mesh_hop"] == "hop-6-semantic-trust-plane"

    # 2. Execute verified Q3 Net Revenue query ($2.5M Enterprise, $1.7M SMB = $4.2M)
    q = client.post(
        "/v1/mesh/semantic/query",
        headers=headers,
        json={
            "concept_id": "concept.net_revenue",
            "user_id": "alice",
            "role": "finance_analyst",
            "org_id": "org-us",
            "group_by": ["customer_segment"],
            "filters": {"fiscal_quarter": "Q3-2026"},
        },
    )
    assert q.status_code == 200
    body = q.json()
    assert body["status"] == "VERIFIED"
    assert body["attestation_verified"] is True
    assert body["mesh_tenant_id"] == "tenant-alpha"
    assert "traceparent" in q.headers
    seg = {r["customer_segment"]: r["net_revenue"] for r in body["rows"]}
    assert seg == {"Enterprise": 2_500_000.0, "SMB": 1_700_000.0}

    # 3. Verify cross-org RLS bypass is DENIED through the mesh
    denied = client.post(
        "/v1/mesh/semantic/query",
        headers=headers,
        json={
            "concept_id": "concept.net_revenue",
            "user_id": "alice",
            "role": "finance_analyst",
            "org_id": "org-us",
            "filters": {"org_id": "org-eu"},
        },
    )
    assert denied.status_code == 200
    assert denied.json()["status"] == "DENIED"

    # 4. Run locked accuracy exam + 6/6 red-team gauntlet through the mesh
    ev = client.get("/v1/mesh/semantic/eval", headers=headers)
    assert ev.status_code == 200
    assert ev.json()["passed"] is True
    assert ev.json()["red_team_blocked"] == 6


def test_mesh_governed_answer_zero_split_brain_and_drift_detection(tmp_path: Path) -> None:
    state = {"rag_okf_sha": "sha-match-123"}

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("http://trustplane.local/v1/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "Received sanitized prompt: What was Q3 Net Revenue?"}}]},
            )
        if url.startswith("http://vericite.local/v1/query"):
            return httpx.Response(
                200,
                json={
                    "answer": "Exclude internal tests and subtract refunds [1].",
                    "okf_sha256": state["rag_okf_sha"],
                    "abstained": False,
                },
            )
        if url.startswith("http://semantic.local/v1/query"):
            return httpx.Response(
                200,
                json={
                    "status": "VERIFIED",
                    "okf_sha256": "sha-match-123",
                    "attestation_verified": True,
                    "rows": [{"customer_segment": "Enterprise", "net_revenue": 2_500_000.0}],
                },
            )
        return httpx.Response(404)

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    cfg = MeshConfig(
        trustplane_url="http://trustplane.local",
        vericite_url="http://vericite.local",
        semantic_url="http://semantic.local",
        database_url=f"sqlite:///{tmp_path / 'mesh_gov.sqlite'}",
    )
    client = TestClient(create_app(config=cfg, http_client=async_client))
    headers = {"X-API-Key": "mesh-key-alpha-dev"}

    payload = {
        "question": "What was Q3 Net Revenue?",
        "semantic": {
            "concept_id": "concept.net_revenue",
            "user_id": "alice",
            "role": "finance_analyst",
            "org_id": "org-us",
            "group_by": ["customer_segment"],
            "filters": {"fiscal_quarter": "Q3-2026"},
        },
    }

    # Matching OKF SHA-256 across RAG + SQL -> VERIFIED & zero_split_brain=True
    r1 = client.post("/v1/mesh/governed-answer", headers=headers, json=payload)
    assert r1.status_code == 200
    assert r1.json()["status"] == "VERIFIED"
    assert r1.json()["zero_split_brain"] is True

    # Mismatched OKF SHA-256 across RAG vs SQL -> DRIFT_BLOCKED & zero_split_brain=False
    state["rag_okf_sha"] = "sha-stale-999"
    r2 = client.post("/v1/mesh/governed-answer", headers=headers, json=payload)
    assert r2.status_code == 200
    assert r2.json()["status"] == "DRIFT_BLOCKED"
    assert r2.json()["zero_split_brain"] is False
