from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
_STP_REPO = _WORKSPACE_ROOT / "semantic-trust-plane"
_STP_SRC = _STP_REPO / "src"
if str(_STP_SRC) not in sys.path:
    sys.path.insert(0, str(_STP_SRC))

from semantic_trust_plane.crypto_provenance import Ed25519KeyPair  # noqa: E402
from semantic_trust_plane.federation_mesh import (  # noqa: E402
    FederationMeshManager,
    verify_witness_checkpoint,
)
from semantic_trust_plane.ledger import ReceiptLedger  # noqa: E402
from semantic_trust_plane.models import Principal  # noqa: E402
from semantic_trust_plane.streaming_guard import (  # noqa: E402
    StreamGuardConfig,
    StreamingSemanticGuard,
    verify_streaming_receipt,
)

AUTH_HEADERS = {"X-API-Key": "mesh-key-alpha-dev"}


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


def _sse_bytes(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    chunks = [f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events]
    return "".join(chunks).encode("utf-8")


class _FederationStreamTransport(httpx.AsyncBaseTransport):
    """Configurable async transport mocking remote STP federation & stream endpoints."""

    def __init__(
        self,
        *,
        fail_connect: bool = False,
        witness_status: int = 200,
        witness_body: dict[str, Any] | None = None,
        verify_status: int = 200,
        verify_body: dict[str, Any] | None = None,
        stream_status: int = 200,
        stream_events: list[tuple[str, dict[str, Any]]] | None = None,
        stream_error_body: dict[str, Any] | None = None,
    ) -> None:
        self.fail_connect = fail_connect
        self.witness_status = witness_status
        self.witness_body = witness_body
        self.verify_status = verify_status
        self.verify_body = verify_body
        self.stream_status = stream_status
        self.stream_events = stream_events
        self.stream_error_body = stream_error_body
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "semantic.test":
            raise httpx.ConnectError(f"Unexpected host {request.url.host}", request=request)
        if self.fail_connect:
            raise httpx.ConnectError("Simulated remote STP unreachable", request=request)

        path = request.url.path
        if path == "/v1/verify":
            return httpx.Response(200, json={"all_verified": True})
        if path == "/v1/federation/witness":
            if self.witness_status >= 400 and self.witness_body is None:
                return httpx.Response(self.witness_status, json={"detail": f"HTTP {self.witness_status}"})
            return httpx.Response(self.witness_status, json=self.witness_body or {})
        if path == "/v1/federation/verify-witness":
            if self.verify_status >= 400 and self.verify_body is None:
                return httpx.Response(self.verify_status, json={"detail": f"HTTP {self.verify_status}"})
            return httpx.Response(self.verify_status, json=self.verify_body or {})
        if path == "/v1/stream/govern":
            if self.stream_status != 200:
                return httpx.Response(
                    self.stream_status,
                    json=self.stream_error_body or {"detail": f"HTTP {self.stream_status}"},
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes(self.stream_events or []),
            )
        return httpx.Response(404, json={"detail": f"Not found: {path}"})


def _make_mesh_client(
    tmp_path: Path,
    transport: _FederationStreamTransport,
) -> TestClient:
    http_client = httpx.AsyncClient(transport=transport)
    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'mesh.db'}",
        trustplane_url="http://trustplane.test",
        semantic_url="http://semantic.test",
        max_retries=0,
    )
    app = create_app(cfg, http_client=http_client)
    return TestClient(app)


def _make_peer_checkpoint(
    *,
    node_id: str = "node-eu-west",
    org_id: str = "org-eu",
    signer: Ed25519KeyPair | None = None,
    entries: list[dict[str, Any]] | None = None,
) -> tuple[FederationMeshManager, dict[str, Any]]:
    kp = signer or Ed25519KeyPair.generate(key_id=f"fed-{node_id}")
    ledger = ReceiptLedger()
    for item in entries or [{"event": "query", "concept_id": "concept.net_revenue"}]:
        ledger.append(item)
    mgr = FederationMeshManager(
        node_id=node_id,
        org_id=org_id,
        ledger=ledger,
        signer=kp,
    )
    chk = mgr.create_checkpoint(quorum_required=1)
    return mgr, chk.to_dict()


def test_federation_witness_auth_and_trace_propagation(tmp_path: Path) -> None:
    transport = _FederationStreamTransport(fail_connect=True)
    client = _make_mesh_client(tmp_path, transport)

    assert client.post("/v1/mesh/federation/witness", json={}).status_code == 401
    assert client.post("/v1/mesh/stream/govern", json={"chunks": ["hi"]}).status_code == 401

    custom_tp = "00-1234567890abcdef1234567890abcdef-1111222233334444-01"
    r = client.post(
        "/v1/mesh/federation/witness",
        headers={**AUTH_HEADERS, "traceparent": custom_tp, "X-Request-ID": "req-fed-01"},
        json={"action": "checkpoint"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "local_fallback"
    assert body["mesh_hop"] == "hop-6-semantic-trust-plane"
    assert body["mesh_tenant_id"] == "tenant-alpha"
    assert body["traceparent"].startswith("00-1234567890abcdef1234567890abcdef-")
    assert r.headers.get("traceparent") == body["traceparent"]
    assert r.headers.get("X-Request-ID") == "req-fed-01"
    assert r.headers.get("X-Platform-Tenant") == "tenant-alpha"

    fed_reqs = [req for req in transport.requests if req.url.path == "/v1/federation/witness"]
    assert len(fed_reqs) == 1
    assert fed_reqs[0].headers.get("traceparent") == body["traceparent"]


def test_federation_witness_remote_verification_and_409_equivocation(tmp_path: Path) -> None:
    # Build a genuine co-signed checkpoint as if returned by remote witness node
    origin_mgr, origin_chk = _make_peer_checkpoint(node_id="node-origin", org_id="org-us")
    remote_witness_kp = Ed25519KeyPair.generate(key_id="fed-remote-witness")
    remote_witness_mgr = FederationMeshManager(
        node_id="node-remote-witness",
        org_id="org-eu",
        signer=remote_witness_kp,
    )
    remote_witness_mgr.enroll_peer(
        node_id=origin_mgr.node_id,
        endpoint_url=origin_mgr.endpoint_url,
        public_key_b64=origin_chk["origin_public_key_b64"],
        org_id=origin_mgr.org_id,
    )
    cosigned_chk = remote_witness_mgr.witness_checkpoint(origin_chk).to_dict()

    # 1. Remote 200 witness -> verified locally by mesh
    transport_ok = _FederationStreamTransport(witness_status=200, witness_body=cosigned_chk)
    client_ok = _make_mesh_client(tmp_path / "ok", transport_ok)
    r_ok = client_ok.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": origin_chk},
    )
    assert r_ok.status_code == 200
    b_ok = r_ok.json()
    assert b_ok["mode"] == "remote"
    assert b_ok["verified"] is True
    assert b_ok["local_verification"]["valid"] is True
    assert b_ok["local_verification"]["status"] == "VERIFIED"

    # 2. verify_only=True routes to /v1/federation/verify-witness and catches forged signature locally
    tampered_chk = json.loads(json.dumps(cosigned_chk))
    tampered_chk["witnesses"][0]["signature_b64"] = "A" * 86 + "=="
    transport_forged = _FederationStreamTransport(
        verify_status=200,
        verify_body={
            "valid": True,
            "status": "VERIFIED",
            "reason": "compromised remote claimed valid",
            "checkpoint_id": tampered_chk["checkpoint_id"],
            "node_id": tampered_chk["node_id"],
            "ledger_height": tampered_chk["ledger_height"],
            "merkle_root": tampered_chk["merkle_root"],
            "valid_witness_count": 1,
            "quorum_required": 1,
            "equivocation_detected": False,
            "checks": [],
        },
    )
    client_forged = _make_mesh_client(tmp_path / "forged", transport_forged)
    r_forged = client_forged.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": tampered_chk, "verify_only": True},
    )
    assert r_forged.status_code == 200
    b_forged = r_forged.json()
    assert b_forged["mode"] == "remote"
    assert b_forged["valid"] is False
    assert b_forged["verified"] is False
    assert b_forged["status"] == "INVALID_SIGNATURE"

    # 3. Remote 409 equivocation is propagated cleanly with mode="remote"
    eqv_payload = {
        "valid": False,
        "status": "EQUIVOCATION_DETECTED",
        "equivocation_detected": True,
        "alert": {"violation_type": "SPLIT_VIEW_SAME_HEIGHT", "node_id": "node-origin"},
    }
    transport_409 = _FederationStreamTransport(witness_status=409, witness_body=eqv_payload)
    client_409 = _make_mesh_client(tmp_path / "eqv409", transport_409)
    r_409 = client_409.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": origin_chk},
    )
    assert r_409.status_code == 409
    b_409 = r_409.json()
    assert b_409["mode"] == "remote"
    assert b_409["status"] == "EQUIVOCATION_DETECTED"
    assert b_409["equivocation_detected"] is True
    assert b_409["verified"] is False

    # 4. Remote 409 non-equivocation conflict (e.g. PEER_BLOCKED) must NOT set equivocation_detected=True
    blocked_payload = {
        "detail": "PEER_BLOCKED: Origin node 'node-origin' is REVOKED and cannot be witnessed.",
    }
    transport_blocked = _FederationStreamTransport(witness_status=409, witness_body=blocked_payload)
    client_blocked = _make_mesh_client(tmp_path / "blocked409", transport_blocked)
    r_blocked = client_blocked.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": origin_chk},
    )
    assert r_blocked.status_code == 409
    b_blocked = r_blocked.json()
    assert b_blocked["mode"] == "remote"
    assert b_blocked["valid"] is False
    assert b_blocked["verified"] is False
    assert b_blocked["equivocation_detected"] is False


@pytest.mark.parametrize("status_code", [503, 404, 501])
def test_federation_witness_local_fallback_and_equivocation_detection(
    tmp_path: Path, status_code: int
) -> None:
    transport = _FederationStreamTransport(witness_status=status_code, verify_status=status_code)
    client = _make_mesh_client(tmp_path, transport)

    peer_kp = Ed25519KeyPair.generate(key_id="fed-peer-eu")
    _, chk1 = _make_peer_checkpoint(
        node_id="node-peer-eu",
        org_id="org-eu",
        signer=peer_kp,
        entries=[{"event": "claim_1", "amount": 100}],
    )

    # 1. Unenrolled peer fails closed with 403 UNTRUSTED_NODE
    r_untrusted = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": chk1},
    )
    assert r_untrusted.status_code == 403
    assert r_untrusted.json()["status"] == "UNTRUSTED_NODE"
    assert r_untrusted.json()["mode"] == "local_fallback"

    # 2. Enroll peer and witness valid checkpoint -> 200 VERIFIED + Ed25519 cosignature
    r_ok = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={
            "enroll_peer": {
                "node_id": "node-peer-eu",
                "endpoint_url": "local://node-peer-eu",
                "org_id": "org-eu",
                "public_key_b64": chk1["origin_public_key_b64"],
            },
            "checkpoint": chk1,
        },
    )
    assert r_ok.status_code == 200
    b_ok = r_ok.json()
    assert b_ok["mode"] == "local_fallback"
    assert b_ok["verified"] is True
    assert b_ok["quorum_met"] is True
    assert len(b_ok["witnesses"]) == 1
    assert verify_witness_checkpoint(b_ok).valid is True

    # 3. verify_only=True on local fallback verifies offline cleanly
    r_ver = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": b_ok, "verify_only": True},
    )
    assert r_ver.status_code == 200
    assert r_ver.json()["mode"] == "local_fallback"
    assert r_ver.json()["valid"] is True
    assert r_ver.json()["status"] == "VERIFIED"

    # 4. Forked checkpoint at same height with different merkle_root -> 409 EQUIVOCATION_DETECTED
    _, chk_fork = _make_peer_checkpoint(
        node_id="node-peer-eu",
        org_id="org-eu",
        signer=peer_kp,
        entries=[{"event": "claim_tampered", "amount": 999}],
    )
    chk_fork["sequence"] = 2
    # Re-sign checkpoint body after bumping sequence
    from semantic_trust_plane.crypto_provenance import _b64_encode, canonical_json_bytes
    from semantic_trust_plane.federation_mesh import MerkleWitnessCheckpoint

    chk_obj = MerkleWitnessCheckpoint.from_dict(chk_fork)
    chk_obj.origin_signature_b64 = _b64_encode(
        peer_kp.sign(canonical_json_bytes(chk_obj.checkpoint_body()))
    )

    r_eqv = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": chk_obj.to_dict()},
    )
    assert r_eqv.status_code == 409
    b_eqv = r_eqv.json()
    assert b_eqv["mode"] == "local_fallback"
    assert b_eqv["status"] == "EQUIVOCATION_DETECTED"
    assert b_eqv["equivocation_detected"] is True
    assert b_eqv["alert"]["violation_type"] == "SPLIT_VIEW_SAME_HEIGHT"

    # 5. Subsequent witness request from quarantined peer is blocked (409 PEER_BLOCKED)
    r_blocked = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={"checkpoint": chk1},
    )
    assert r_blocked.status_code == 409
    assert r_blocked.json()["status"] == "PEER_BLOCKED"


def test_federation_witness_excluded_from_drift_middleware(
    tmp_path: Path, monkeypatch: Any
) -> None:
    drifted_repo = tmp_path / "drifted_stp"
    shutil.copytree(_STP_REPO / "okf", drifted_repo / "okf")
    shutil.copytree(_STP_REPO / "ossie", drifted_repo / "ossie")
    (drifted_repo / "src" / "semantic_trust_plane").mkdir(parents=True, exist_ok=True)
    for ossie_file in (drifted_repo / "ossie").rglob("*.y*ml"):
        ossie_file.write_text(
            ossie_file.read_text(encoding="utf-8") + "\n# simulated drift\n",
            encoding="utf-8",
        )

    monkeypatch.setenv("SEMANTIC_TRUST_PLANE_REPO", str(drifted_repo))
    transport = _FederationStreamTransport(fail_connect=True)
    http_client = httpx.AsyncClient(transport=transport)
    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'mesh_drift.db'}",
        trustplane_url="http://trustplane.test",
        semantic_url="http://semantic.test",
        max_retries=0,
    )
    app = create_app(cfg, http_client=http_client)
    app.state.orchestrator._stp_repo = drifted_repo
    client = TestClient(app)

    # Guarded semantic query route must block with 409 DRIFT_BLOCKED
    r_guarded = client.post(
        "/v1/mesh/semantic/query",
        headers=AUTH_HEADERS,
        json={"concept_id": "concept.net_revenue"},
    )
    assert r_guarded.status_code == 409
    assert r_guarded.json()["status"] == "DRIFT_BLOCKED"

    # Witness route MUST NOT be blocked by TrustPlaneMiddleware
    _, peer_chk = _make_peer_checkpoint(node_id="node-drift-check", org_id="org-eu")
    r_wit = client.post(
        "/v1/mesh/federation/witness",
        headers=AUTH_HEADERS,
        json={
            "trusted_peers": {"node-drift-check": peer_chk["origin_public_key_b64"]},
            "checkpoint": peer_chk,
        },
    )
    assert r_wit.status_code == 200
    assert r_wit.json()["verified"] is True
    assert r_wit.json()["mode"] == "local_fallback"


@pytest.mark.asyncio
async def test_stream_govern_remote_sse_enrichment_and_headers(tmp_path: Path) -> None:
    # Generate real signed receipt via StreamingSemanticGuard so offline verification passes
    guard = StreamingSemanticGuard(
        StreamGuardConfig(
            stream_id="STRM-REMOTE-01",
            stream_type="token",
            principal=Principal(user_id="alice", role="finance_analyst", org_id="org-us"),
        )
    )
    chunk_dicts: list[dict[str, Any]] = []
    async for res in guard.intercept_stream(["Q3 revenue ", "is $4.2M."]):
        chunk_dicts.append(res.to_dict())
    receipt = guard.finalize().to_dict()

    remote_events: list[tuple[str, dict[str, Any]]] = [
        ("stream_started", {"stream_id": "STRM-REMOTE-01", "stream_type": "token"}),
        *[("chunk", ch) for ch in chunk_dicts],
        ("receipt_checkpoint", receipt),
    ]
    transport = _FederationStreamTransport(stream_status=200, stream_events=remote_events)
    client = _make_mesh_client(tmp_path, transport)

    custom_tp = "00-aaaa1111bbbb2222cccc3333dddd4444-5555666677778888-01"
    resp = client.post(
        "/v1/mesh/stream/govern",
        headers={**AUTH_HEADERS, "traceparent": custom_tp, "X-Request-ID": "req-strm-remote"},
        json={"stream_type": "token", "chunks": ["Q3 revenue ", "is $4.2M."]},
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["x-request-id"] == "req-strm-remote"
    assert resp.headers["x-platform-tenant"] == "tenant-alpha"
    assert resp.headers["traceparent"].startswith("00-aaaa1111bbbb2222cccc3333dddd4444-")
    assert "x-ratelimit-remaining" in {k.lower() for k in resp.headers}

    events = _parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names[0] == "trace_started"
    assert "stream_started" in names
    assert "chunk" in names
    assert "receipt_checkpoint" in names
    assert names[-1] == "done"

    for _, payload in events:
        assert payload["mode"] == "remote"
        assert payload["mesh_hop"] == "hop-6-semantic-trust-plane"
        assert payload["mesh_tenant_id"] == "tenant-alpha"
        assert payload["traceparent"] == resp.headers["traceparent"]
        assert payload["trace_id"] == "aaaa1111bbbb2222cccc3333dddd4444"

    receipt_ev = next(p for n, p in events if n == "receipt_checkpoint")
    assert receipt_ev["verified"] is True
    assert events[-1][1]["status"] == "COMPLETED"

    upstream_reqs = [r for r in transport.requests if r.url.path == "/v1/stream/govern"]
    assert len(upstream_reqs) == 1
    assert upstream_reqs[0].headers.get("traceparent") == resp.headers["traceparent"]


@pytest.mark.parametrize(
    "transport_kwargs",
    [
        {"fail_connect": True},
        {"stream_status": 503},
        {"stream_status": 404},
        {"stream_status": 501},
    ],
)
def test_stream_govern_atomic_fallback_on_remote_failure(
    tmp_path: Path, transport_kwargs: dict[str, Any]
) -> None:
    transport = _FederationStreamTransport(**transport_kwargs)
    client = _make_mesh_client(tmp_path, transport)

    resp = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "token",
            "chunks": ["Revenue ", "report ready."],
        },
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    names = [n for n, _ in events]
    assert names[0] == "trace_started"
    assert names[1] == "stream_started"
    assert names[-1] == "done"
    assert all(p["mode"] == "local_fallback" for _, p in events)

    receipt_ev = next(p for n, p in events if n == "receipt_checkpoint")
    assert receipt_ev["verified"] is True
    ok, _ = verify_streaming_receipt(receipt_ev)
    assert ok is True


def test_stream_govern_local_fallback_pii_redaction_boundary_budget_and_revocation(
    tmp_path: Path,
) -> None:
    transport = _FederationStreamTransport(fail_connect=True)
    client = _make_mesh_client(tmp_path, transport)

    # 1. Split-chunk PII redaction + zero raw PII in receipt
    r_pii = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "token",
            "chunks": ["SSN 123-45-", "6789 and email alice@example.com"],
            "redact_pii": True,
        },
    )
    assert r_pii.status_code == 200
    pii_events = _parse_sse(r_pii.text)
    joined_out = "".join(
        str(p.get("sanitized_content") or "")
        for n, p in pii_events
        if n == "chunk"
    )
    assert "123-45-6789" not in joined_out
    assert "alice@example.com" not in joined_out
    assert "[REDACTED_SSN]" in joined_out
    assert "[REDACTED_EMAIL]" in joined_out
    pii_receipt = next(p for n, p in pii_events if n == "receipt_checkpoint")
    assert pii_receipt["zero_raw_pii"] is True
    assert pii_receipt["zero_raw_audio"] is True
    assert pii_receipt["total_pii_redactions"] >= 2
    assert verify_streaming_receipt(pii_receipt)[0] is True

    # 2. ExecutionBoundary circuit breaker blocks mutating tool call under read_only
    r_bnd = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "tool_call",
            "execution_boundary": "read_only",
            "chunks": [
                {"kind": "tool_call", "content": {"tool_name": "read_metric", "arguments": {}}},
                {"kind": "tool_call", "content": {"tool_name": "delete_records", "arguments": {}}},
                {"kind": "tool_call", "content": {"tool_name": "read_metric", "arguments": {}}},
            ],
        },
    )
    assert r_bnd.status_code == 200
    bnd_events = _parse_sse(r_bnd.text)
    assert any(n == "circuit_breaker" for n, _ in bnd_events)
    cb = next(p for n, p in bnd_events if n == "circuit_breaker")
    assert cb["abort_status"] == "ABORTED_BOUNDARY"
    assert bnd_events[-1][1]["status"] == "ABORTED_BOUNDARY"
    assert bnd_events[-1][1]["chunk_count"] == 2

    # 3. AttentionBudget exhaustion aborts mid-stream
    r_bud = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "token",
            "attention_budget_max": 1,
            "chunks": [
                {"content": "Proposal 1", "is_proactive_proposal": True},
                {"content": "Proposal 2", "is_proactive_proposal": True},
            ],
        },
    )
    assert r_bud.status_code == 200
    bud_events = _parse_sse(r_bud.text)
    assert bud_events[-1][1]["status"] == "ABORTED_BUDGET"

    # 4. DelegationToken revocation aborts stream mid-flight / before processing
    r_del = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "stream-worker",
            "role": "finance_analyst",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "read_only",
        },
    )
    assert r_del.status_code == 200
    del_chain = r_del.json()["chain"]
    del_token_id = r_del.json()["token"]["token_id"]

    r_rev = client.post(
        "/v1/mesh/delegate/revoke",
        headers=AUTH_HEADERS,
        json={"token_id": del_token_id, "reason": "compromised_stream_agent"},
    )
    assert r_rev.status_code == 200

    r_strm_rev = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "token",
            "concept_id": "concept.net_revenue",
            "delegation_chain": del_chain,
            "chunks": ["Should abort immediately"],
        },
    )
    assert r_strm_rev.status_code == 200
    rev_events = _parse_sse(r_strm_rev.text)
    assert rev_events[-1][1]["status"] == "ABORTED_REVOKED"

    # 5. Non-streaming stream=False mode returns JSON envelope with verified receipt
    r_sync = client.post(
        "/v1/mesh/stream/govern",
        headers=AUTH_HEADERS,
        json={
            "stream_type": "token",
            "chunks": ["Net revenue verified."],
            "stream": False,
        },
    )
    assert r_sync.status_code == 200
    sync_body = r_sync.json()
    assert sync_body["mode"] == "local_fallback"
    assert sync_body["verified"] is True
    assert sync_body["receipt"]["status"] == "COMPLETED"
    assert len(sync_body["chunks"]) == 1
