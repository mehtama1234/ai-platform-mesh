"""M5 (Leaps 1, 2, 5) black-box acceptance tests for AI Platform Mesh."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

import httpx

from platform_mesh.api import create_app
from platform_mesh.auth import AuthContext
from platform_mesh.config import MeshConfig
from platform_mesh.orchestrator import _resolve_semantic_trust_plane_repo
from platform_mesh.tracing import parse_or_create_trace

API_KEY = "mesh-key-alpha-dev"


def _make_config(tmp_path: Path, *, semantic_url: str = "http://127.0.0.1:18006") -> MeshConfig:
    return MeshConfig(
        trustplane_url="http://trustplane.local",
        inferlens_url="http://inferlens.local",
        vericite_url="http://vericite.local",
        clinical_url="http://clinical.local",
        dataforge_url="http://dataforge.local",
        semantic_url=semantic_url,
        database_url=f"sqlite:///{tmp_path / 'mesh_test.sqlite'}",
        max_retries=0,
    )


def _create_drifted_stp_repo(tmp_path: Path, source_repo: Path) -> Path:
    drifted_root = tmp_path / "drifted_stp"
    shutil.copytree(source_repo / "okf", drifted_root / "okf")
    shutil.copytree(source_repo / "ossie", drifted_root / "ossie")
    ossie_file = drifted_root / "ossie" / "finance_revenue.yaml"
    ossie_file.write_text(
        ossie_file.read_text(encoding="utf-8").replace('unit: "USD"', 'unit: "EUR"'),
        encoding="utf-8",
    )
    return drifted_root


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        data_obj: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_obj = json.loads(line[len("data:") :].strip())
        if ev_name:
            events.append((ev_name, data_obj))
    return events


def _build_mock_transport(
    *,
    rag_response: dict[str, Any] | None = None,
    sem_response: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("http://trustplane.local/v1/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            user_msg = body["messages"][0]["content"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": f"Received sanitized prompt: {user_msg}"}}
                    ]
                },
                headers={
                    "X-TrustPlane-Decision": "allow",
                    "X-TrustPlane-PII-Redacted": "0",
                    "X-TrustPlane-Risk-Score": "0.02",
                },
            )
        if url.startswith("http://inferlens.local/v1/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Mock inference response."}}]},
                headers={
                    "X-InferLens-Backend": "primary-mock",
                    "X-InferLens-Latency-Ms": "4.2",
                },
            )
        if url.startswith("http://inferlens.local/v1/metrics"):
            return httpx.Response(200, json={"total_failovers": 0})
        if url.startswith("http://vericite.local/v1/query"):
            payload = rag_response if rag_response is not None else {
                "answer": "Grounded answer.",
                "abstained": False,
                "confidence": 0.94,
                "citation_precision": 1.0,
                "claims": [{"claim": "Grounded.", "supported": True}],
            }
            return httpx.Response(200, json=payload)
        if url.startswith("http://clinical.local/v1/queue"):
            return httpx.Response(200, json={"cases": []})
        if url.startswith("http://dataforge.local/v1/audit/dataset"):
            req_json = json.loads(request.content.decode("utf-8"))
            n = len(req_json.get("train_records", []))
            return httpx.Response(
                200,
                json={
                    "cleaned_count": n,
                    "dedup": {"duplicate_rate": 0.0},
                    "leakage": {"leakage_rate": 0.0},
                },
            )
        if url.startswith("http://dataforge.local/v1/train/smoke"):
            return httpx.Response(
                200,
                json={
                    "training": {
                        "uncleaned_best_win_rate": 0.62,
                        "cleaned_best_win_rate": 0.78,
                        "win_rate_delta": 0.16,
                        "best_beta": 0.1,
                        "cleaned_best_kl": 0.012,
                        "run_mode": "cpu_preference_smoke",
                    },
                    "ledger_entry": {
                        "entry_id": "df-001",
                        "entry_hash": "a" * 64,
                    },
                },
            )
        if url.endswith("/v1/query") and "18006" in url:
            if sem_response is not None:
                return httpx.Response(200, json=sem_response)
            return httpx.Response(404, json={"detail": "Not configured"})
        return httpx.Response(404, json={"detail": f"Unhandled mock URL: {url}"})

    return httpx.MockTransport(handler)


async def test_pure_asgi_trust_middleware_headers_drift_409_and_sse_streaming(tmp_path: Path) -> None:
    stp_repo = _resolve_semantic_trust_plane_repo()
    assert stp_repo is not None

    from semantic_trust_plane.middleware import SemanticMiddlewareConfig, TrustPlaneMiddleware

    # 1. Default / custom pure-ASGI middleware injects verification headers and preserves SSE streams
    transport = _build_mock_transport()
    http_client = httpx.AsyncClient(transport=transport)
    cfg = _make_config(tmp_path)
    # Guard /v1/ so we prove pure-ASGI middleware even wraps SSE endpoints without breaking them
    broad_mw = TrustPlaneMiddleware(
        SemanticMiddlewareConfig(
            repo_root=stp_repo,
            enforce_attestation=True,
            guarded_prefixes=("/v1/mesh/semantic/", "/v1/mesh/governed-answer", "/v1/mesh/execute/stream", "/v1/mesh/flywheel/stream"),
        )
    )
    app = create_app(cfg, http_client=http_client, trust_middleware=broad_mw)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # Guarded semantic endpoint gets X-Semantic-Trust-Verified and X-OKF-SHA256
            fed_resp = await client.post(
                "/v1/mesh/semantic/federate",
                headers={"X-API-Key": API_KEY},
                json={
                    "sub_queries": [
                        {"concept_id": "concept.net_revenue", "dialect": "postgres", "alias": "fin"},
                        {"concept_id": "concept.inventory_at_risk", "dialect": "snowflake", "alias": "sc"},
                    ],
                    "user_id": "exec-1",
                    "role": "executive",
                    "org_id": "org-us",
                    "join_keys": ["org_id"],
                },
            )
            assert fed_resp.status_code == 200
            assert fed_resp.headers.get("x-semantic-trust-verified") == "true"
            assert len(fed_resp.headers.get("x-okf-sha256", "")) == 64

            # SSE /v1/mesh/execute/stream streams chunks cleanly through pure-ASGI middleware
            async with client.stream(
                "POST",
                "/v1/mesh/execute/stream",
                headers={"X-API-Key": API_KEY},
                json={"prompt": "Explain net revenue recognition.", "workflow": "rag"},
            ) as sse_exec:
                assert sse_exec.status_code == 200
                assert "text/event-stream" in sse_exec.headers.get("content-type", "")
                assert sse_exec.headers.get("x-semantic-trust-verified") == "true"
                raw_exec = (await sse_exec.aread()).decode("utf-8")

            exec_events = _parse_sse_events(raw_exec)
            exec_names = [ev for ev, _ in exec_events]
            assert "trace_started" in exec_names
            assert "hop_completed" in exec_names
            assert exec_names[-1] == "done"

            # SSE /v1/mesh/flywheel/stream streams chunks cleanly through pure-ASGI middleware
            async with client.stream(
                "POST",
                "/v1/mesh/flywheel/stream",
                headers={"X-API-Key": API_KEY},
                json={"include_clinical_overrides": True, "epochs": 20},
            ) as sse_fw:
                assert sse_fw.status_code == 200
                assert "text/event-stream" in sse_fw.headers.get("content-type", "")
                raw_fw = (await sse_fw.aread()).decode("utf-8")

            fw_events = _parse_sse_events(raw_fw)
            fw_names = [ev for ev, _ in fw_events]
            assert "flywheel_started" in fw_names
            assert "hygiene_audited" in fw_names
            assert "dpo_training_completed" in fw_names
            assert fw_names[-1] == "done"
    finally:
        await http_client.aclose()
        app.state.store.close()

    # 2. Simulated OKF <-> Ossie drift returns 409 on guarded routes when enforce_attestation=True
    drifted_repo = _create_drifted_stp_repo(tmp_path, stp_repo)
    drift_mw = TrustPlaneMiddleware(
        SemanticMiddlewareConfig(
            repo_root=drifted_repo,
            enforce_attestation=True,
            guarded_prefixes=("/v1/mesh/semantic/", "/v1/mesh/governed-answer"),
        )
    )
    drift_client = httpx.AsyncClient(transport=_build_mock_transport())
    drift_app = create_app(_make_config(tmp_path / "drift"), http_client=drift_client, trust_middleware=drift_mw)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=drift_app),
            base_url="http://testserver",
        ) as client:
            blocked_sem = await client.post(
                "/v1/mesh/semantic/federate",
                headers={"X-API-Key": API_KEY},
                json={
                    "sub_queries": [{"concept_id": "concept.net_revenue", "dialect": "postgres"}],
                    "role": "executive",
                    "org_id": "org-us",
                },
            )
            assert blocked_sem.status_code == 409
            assert blocked_sem.headers.get("x-semantic-trust-verified") == "false"
            assert blocked_sem.json()["status"] == "DRIFT_BLOCKED"

            blocked_gov = await client.post(
                "/v1/mesh/governed-answer",
                headers={"X-API-Key": API_KEY},
                json={
                    "question": "What is Q3 net revenue?",
                    "semantic": {"concept_id": "concept.net_revenue"},
                },
            )
            assert blocked_gov.status_code == 409
            assert blocked_gov.json()["status"] == "DRIFT_BLOCKED"

            # Unguarded /health still returns 200
            health = await client.get("/health")
            assert health.status_code == 200
    finally:
        await drift_client.aclose()
        drift_app.state.store.close()


async def test_run_governed_answer_split_brain_checks_and_provenance(tmp_path: Path) -> None:
    stp_repo = _resolve_semantic_trust_plane_repo()
    assert stp_repo is not None

    from semantic_trust_plane.crypto_provenance import (
        Ed25519KeyPair,
        canonical_json_bytes,
        sha256_hex,
    )

    sem_sha = "1f83a4963528721e813cbae0eaf8f968229f8f9343b67f77a1147c14cce5b2ef"
    other_sha = "0" * 64
    sem_payload = {
        "status": "VERIFIED",
        "concept_id": "concept.net_revenue",
        "okf_sha256": sem_sha,
        "rows": [{"customer_segment": "Enterprise", "net_revenue": 125000.0}],
    }
    semantic_req = {
        "concept_id": "concept.net_revenue",
        "user_id": "alice",
        "role": "finance_analyst",
        "org_id": "org-us",
        "group_by": ["customer_segment"],
    }
    auth = AuthContext(
        tenant_id="tenant-alpha",
        display_name="Alpha Research Org",
        tier="enterprise",
        auth_method="api_key",
        subject="alice",
        allowed_workflows=("semantic",),
        rate_limit_rpm=300,
    )

    # Case 1: Matching rag_okf_sha == sem_okf_sha -> VERIFIED + verifiable Ed25519/Merkle provenance
    rag_match = {
        "answer": "Net Revenue excludes internal tests and subtracts refunds.",
        "abstained": False,
        "okf_sha256": sem_sha,
        "claims": [{"claim": "Net revenue policy", "supported": True, "doc_id": "concept.net_revenue", "okf_sha256": sem_sha}],
    }
    c1 = httpx.AsyncClient(transport=_build_mock_transport(rag_response=rag_match, sem_response=sem_payload))
    app1 = create_app(_make_config(tmp_path / "case1"), http_client=c1)
    try:
        trace1 = parse_or_create_trace()
        status_code, body = await app1.state.orchestrator.run_governed_answer(
            auth=auth,
            trace=trace1,
            question="What is Net Revenue?",
            semantic_payload=semantic_req,
        )
        assert status_code == 200
        assert body["status"] == "VERIFIED"
        assert body["zero_split_brain"] is True
        assert body["okf_sha256_rag"] == sem_sha
        assert body["okf_sha256_semantic"] == sem_sha

        expected_merkle = sha256_hex(
            (
                sha256_hex(canonical_json_bytes(rag_match))
                + sha256_hex(canonical_json_bytes(sem_payload))
            ).encode("utf-8")
        )
        assert body["merkle_root"] == expected_merkle
        assert body["provenance"]["schema"] == "semantic-trust-plane.provenance.v1"

        prov_bytes = canonical_json_bytes(
            {
                "trace_id": trace1.trace_id,
                "question": "What is Net Revenue?",
                "status": "VERIFIED",
                "zero_split_brain": True,
                "okf_sha256_rag": sem_sha,
                "okf_sha256_semantic": sem_sha,
                "merkle_root": expected_merkle,
            }
        )
        assert (
            Ed25519KeyPair.verify(
                base64.b64decode(body["ed25519_public_key"]),
                prov_bytes,
                base64.b64decode(body["ed25519_signature"]),
            )
            is True
        )
    finally:
        await c1.aclose()
        app1.state.store.close()

    # Case 2: Mismatched rag_okf_sha != sem_okf_sha -> DRIFT_BLOCKED
    rag_mismatch = {
        "answer": "Stale policy.",
        "abstained": False,
        "okf_sha256": other_sha,
        "claims": [],
    }
    c2 = httpx.AsyncClient(transport=_build_mock_transport(rag_response=rag_mismatch, sem_response=sem_payload))
    app2 = create_app(_make_config(tmp_path / "case2"), http_client=c2)
    try:
        status_code, body = await app2.state.orchestrator.run_governed_answer(
            auth=auth,
            trace=parse_or_create_trace(),
            question="What is Net Revenue?",
            semantic_payload=semantic_req,
        )
        assert status_code == 200
        assert body["status"] == "DRIFT_BLOCKED"
        assert body["zero_split_brain"] is False
        assert "mismatch" in body["split_brain_reason"].lower()
    finally:
        await c2.aclose()
        app2.state.store.close()

    # Case 3: Cited concept.* doc with missing okf_sha256 -> DRIFT_BLOCKED
    rag_missing_doc_sha = {
        "answer": "Cited OKF concept without hash.",
        "abstained": False,
        "claims": [{"claim": "Net revenue", "supported": True, "concept_id": "concept.net_revenue"}],
    }
    c3 = httpx.AsyncClient(transport=_build_mock_transport(rag_response=rag_missing_doc_sha, sem_response=sem_payload))
    app3 = create_app(_make_config(tmp_path / "case3"), http_client=c3)
    try:
        status_code, body = await app3.state.orchestrator.run_governed_answer(
            auth=auth,
            trace=parse_or_create_trace(),
            question="What is Net Revenue?",
            semantic_payload=semantic_req,
        )
        assert status_code == 200
        assert body["status"] == "DRIFT_BLOCKED"
        assert body["zero_split_brain"] is False
        assert "missing okf_sha256" in body["split_brain_reason"].lower()
    finally:
        await c3.aclose()
        app3.state.store.close()

    # Case 4: Cited concept.* doc with mismatched okf_sha256 -> DRIFT_BLOCKED
    rag_bad_doc_sha = {
        "answer": "Cited OKF concept with stale hash.",
        "abstained": False,
        "documents": [{"doc_id": "concept.net_revenue", "okf_sha256": other_sha}],
    }
    c4 = httpx.AsyncClient(transport=_build_mock_transport(rag_response=rag_bad_doc_sha, sem_response=sem_payload))
    app4 = create_app(_make_config(tmp_path / "case4"), http_client=c4)
    try:
        status_code, body = await app4.state.orchestrator.run_governed_answer(
            auth=auth,
            trace=parse_or_create_trace(),
            question="What is Net Revenue?",
            semantic_payload=semantic_req,
        )
        assert status_code == 200
        assert body["status"] == "DRIFT_BLOCKED"
        assert body["zero_split_brain"] is False
    finally:
        await c4.aclose()
        app4.state.store.close()

    # Case 5: Non-OKF RAG backwards compatibility (no okf_sha256, no concept.* docs) -> VERIFIED
    rag_legacy = {
        "answer": "SQLite FTS5 bm25() returns negative numbers.",
        "abstained": False,
        "claims": [{"claim": "Negative sign convention", "supported": True, "doc_id": "fts5_manual.md"}],
    }
    c5 = httpx.AsyncClient(transport=_build_mock_transport(rag_response=rag_legacy, sem_response=sem_payload))
    app5 = create_app(_make_config(tmp_path / "case5"), http_client=c5)
    try:
        status_code, body = await app5.state.orchestrator.run_governed_answer(
            auth=auth,
            trace=parse_or_create_trace(),
            question="What is Net Revenue?",
            semantic_payload=semantic_req,
        )
        assert status_code == 200
        assert body["status"] == "VERIFIED"
        assert body["zero_split_brain"] is True
        assert "ed25519_signature" in body
        assert "merkle_root" in body
    finally:
        await c5.aclose()
        app5.state.store.close()


async def test_http_e2e_federate_and_governed_actions_lifecycle(tmp_path: Path) -> None:
    stp_repo = _resolve_semantic_trust_plane_repo()
    assert stp_repo is not None

    from semantic_trust_plane.engine import SemanticTrustEngine
    from semantic_trust_plane.models import Principal, QueryRequest
    from semantic_trust_plane.warehouse import init_warehouse

    # Force local_fallback for /v1/federated/query and /v1/actions/* by returning 404 on remote
    http_client = httpx.AsyncClient(transport=_build_mock_transport())
    cfg = _make_config(tmp_path)
    app = create_app(cfg, http_client=http_client)
    conn = init_warehouse()

    try:
        # Record a verified read receipt into orchestrator.semantic_ledger for action contract binding
        engine = SemanticTrustEngine(
            stp_repo,
            conn,
            ledger=app.state.orchestrator.semantic_ledger,
        )
        read_decision = engine.execute(
            QueryRequest(
                principal=Principal(
                    user_id="sam",
                    role="procurement_ops",
                    org_id="org-us",
                ),
                concept_id="concept.procurement_duplicate_review",
            )
        )
        assert read_decision.status == "VERIFIED"
        exposure = read_decision.rows[0]["duplicate_invoice_exposure_usd"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # 1. POST /v1/mesh/semantic/federate across Postgres + Databricks
            fed_resp = await client.post(
                "/v1/mesh/semantic/federate",
                headers={"X-API-Key": API_KEY},
                json={
                    "sub_queries": [
                        {"concept_id": "concept.net_revenue", "dialect": "postgres", "alias": "fin"},
                        {"concept_id": "concept.inventory_at_risk", "dialect": "databricks", "alias": "sc"},
                    ],
                    "user_id": "exec-1",
                    "role": "executive",
                    "org_id": "org-us",
                    "join_keys": ["org_id"],
                },
            )
            assert fed_resp.status_code == 200
            assert fed_resp.headers.get("x-semantic-trust-verified") == "true"
            assert len(fed_resp.headers.get("x-okf-sha256", "")) == 64
            fed_body = fed_resp.json()
            assert fed_body["status"] == "VERIFIED"
            assert len(fed_body["federated_merkle_root"]) == 64
            assert len(fed_body["receipt_hash"]) == 64
            assert {sr["dialect"] for sr in fed_body["sub_receipts"]} == {"postgres", "databricks"}
            assert len(fed_body["rows"]) == 1

            # Fail-closed RBAC check via HTTP
            fed_denied = await client.post(
                "/v1/mesh/semantic/federate",
                headers={"X-API-Key": API_KEY},
                json={
                    "sub_queries": [
                        {"concept_id": "concept.hr_people_ops_exceptions", "dialect": "postgres"},
                    ],
                    "user_id": "sam",
                    "role": "procurement_ops",
                    "org_id": "org-us",
                },
            )
            assert fed_denied.status_code == 200
            assert fed_denied.json()["status"] == "DENIED"
            assert fed_denied.json()["rows"] == []

            # 2. HTTP E2E Action Contracts: draft -> execute(409) -> sign x2 -> execute(200) -> rollback(200)
            initial_state = {"invoice_id": "AP-772", "status": "PENDING_REVIEW", "hold": False}
            draft_resp = await client.post(
                "/v1/mesh/semantic/actions/draft",
                headers={"X-API-Key": API_KEY},
                json={
                    "concept_id": "concept.procurement_duplicate_review",
                    "action_type": "freeze_duplicate_invoice",
                    "target_system": "erp_ap",
                    "target_resource_id": "AP-772",
                    "read_receipt_hash": read_decision.receipt_hash,
                    "user_id": "sam",
                    "role": "procurement_ops",
                    "org_id": "org-us",
                    "proposed_changes": {"status": "FROZEN", "hold": True},
                    "preconditions": [
                        {"field": "duplicate_invoice_exposure_usd", "op": ">", "value": 10000}
                    ],
                    "required_quorum": 2,
                    "required_roles": ["procurement_ops", "finance_controller"],
                    "rationale": "Freeze suspected duplicate AP invoice.",
                    "read_context": {"duplicate_invoice_exposure_usd": exposure},
                    "initial_state": initial_state,
                },
            )
            assert draft_resp.status_code == 200
            draft_body = draft_resp.json()
            contract_id = draft_body["contract_id"]
            assert draft_body["status"] == "DRAFTED"
            pre_sha = draft_body["shadow_diff"]["pre_state_sha256"]

            # Execute blocked prior to quorum -> 409
            blocked_exec = await client.post(
                f"/v1/mesh/semantic/actions/{contract_id}/execute",
                headers={"X-API-Key": API_KEY},
                json={"executed_by": "sam"},
            )
            assert blocked_exec.status_code == 409
            assert "BLOCKED_QUORUM" in blocked_exec.json()["detail"]

            # Sign 1/2
            sign1 = await client.post(
                f"/v1/mesh/semantic/actions/{contract_id}/sign",
                headers={"X-API-Key": API_KEY},
                json={
                    "signer_id": "sam",
                    "signer_role": "procurement_ops",
                    "org_id": "org-us",
                    "approve": True,
                    "meaning": "Verified duplicate AP exposure over $10k.",
                },
            )
            assert sign1.status_code == 200
            assert sign1.json()["status"] == "QUORUM_PENDING"

            # Sign 2/2 -> QUORUM_MET
            sign2 = await client.post(
                f"/v1/mesh/semantic/actions/{contract_id}/sign",
                headers={"X-API-Key": API_KEY},
                json={
                    "signer_id": "elena",
                    "signer_role": "finance_controller",
                    "org_id": "org-us",
                    "approve": True,
                    "meaning": "Controller approves freeze on duplicate AP invoice.",
                },
            )
            assert sign2.status_code == 200
            assert sign2.json()["status"] == "QUORUM_MET"

            # Execute succeeds -> 200 EXECUTED
            exec_resp = await client.post(
                f"/v1/mesh/semantic/actions/{contract_id}/execute",
                headers={"X-API-Key": API_KEY},
                json={"executed_by": "mesh-operator"},
            )
            assert exec_resp.status_code == 200
            exec_body = exec_resp.json()
            assert exec_body["status"] == "EXECUTED"
            assert exec_body["post_state_sha256"] != pre_sha
            assert exec_body["rollback_token"]
            assert app.state.orchestrator.action_connector.get_state("erp_ap", "AP-772") == {
                "invoice_id": "AP-772",
                "status": "FROZEN",
                "hold": True,
            }

            # Rollback succeeds -> 200 ROLLED_BACK + rollback_verified
            rb_resp = await client.post(
                f"/v1/mesh/semantic/actions/{contract_id}/rollback",
                headers={"X-API-Key": API_KEY},
                json={
                    "rollback_token": exec_body["rollback_token"],
                    "actor_id": "elena",
                    "actor_role": "finance_controller",
                    "reason": "Cleared duplicate AP alert.",
                },
            )
            assert rb_resp.status_code == 200
            rb_body = rb_resp.json()
            assert rb_body["status"] == "ROLLED_BACK"
            assert rb_body["rollback_verified"] is True
            assert rb_body["post_rollback_state_sha256"] == pre_sha
            assert app.state.orchestrator.action_connector.get_state("erp_ap", "AP-772") == initial_state
    finally:
        conn.close()
        await http_client.aclose()
        app.state.store.close()
