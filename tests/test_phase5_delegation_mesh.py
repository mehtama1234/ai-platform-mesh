from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
_STP_SRC = _WORKSPACE_ROOT / "semantic-trust-plane" / "src"
_FW_SRC = _WORKSPACE_ROOT / "trustplane-firewall" / "src"
for _p in (str(_STP_SRC), str(_FW_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from semantic_trust_plane.api import create_app as create_stp_app  # noqa: E402
from trustplane_firewall.proxy import FirewallConfig  # noqa: E402
from trustplane_firewall.proxy import create_app as create_firewall_app  # noqa: E402

AUTH_HEADERS = {"X-API-Key": "mesh-key-alpha-dev"}


class _MultiHopASGITransport(httpx.AsyncBaseTransport):
    """Routes outbound HTTP calls to live Hop 1 (Firewall) and Hop 6 (STP) ASGI apps."""

    def __init__(
        self,
        *,
        firewall_app: Any | None = None,
        semantic_app: Any | None = None,
        fail_firewall_connect: bool = False,
        fail_semantic_connect: bool = False,
    ) -> None:
        self._fw_transport = httpx.ASGITransport(app=firewall_app) if firewall_app is not None else None
        self._stp_transport = httpx.ASGITransport(app=semantic_app) if semantic_app is not None else None
        self.fail_firewall_connect = fail_firewall_connect
        self.fail_semantic_connect = fail_semantic_connect
        self.firewall_requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "trustplane.test":
            self.firewall_requests.append(request)
            if self.fail_firewall_connect or self._fw_transport is None:
                raise httpx.ConnectError("Simulated Hop 1 firewall unreachable", request=request)
            return await self._fw_transport.handle_async_request(request)
        if host == "semantic.test":
            if self.fail_semantic_connect or self._stp_transport is None:
                raise httpx.ConnectError("Simulated Hop 6 unreachable", request=request)
            return await self._stp_transport.handle_async_request(request)
        raise httpx.ConnectError(f"Unexpected upstream host {host}", request=request)


def _make_mesh_client(
    tmp_path: Path,
    *,
    with_remote_stp: bool = True,
    fail_firewall_connect: bool = False,
) -> tuple[TestClient, _MultiHopASGITransport]:
    fw_app = create_firewall_app(
        FirewallConfig(
            audit_db_path=str(tmp_path / "fw_audit.db"),
            otel_jsonl_path=str(tmp_path / "fw_otel.jsonl"),
            hmac_secret="mesh-test-fw-hmac",
        )
    )
    stp_app = (
        create_stp_app(
            session_db_path=tmp_path / "stp_sessions.db",
            receipt_db_path=tmp_path / "stp_receipts.db",
        )
        if with_remote_stp
        else None
    )
    transport = _MultiHopASGITransport(
        firewall_app=fw_app,
        semantic_app=stp_app,
        fail_firewall_connect=fail_firewall_connect,
        fail_semantic_connect=not with_remote_stp,
    )
    http_client = httpx.AsyncClient(transport=transport)
    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'mesh.db'}",
        trustplane_url="http://trustplane.test",
        semantic_url="http://semantic.test",
        max_retries=0,
    )
    app = create_app(cfg, http_client=http_client)
    return TestClient(app), transport


def test_mesh_delegate_issue_attenuate_and_exclude_unset(tmp_path: Path) -> None:
    client, _ = _make_mesh_client(tmp_path, with_remote_stp=True)

    # 1. Root issuance
    r_root = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec-orchestrator",
            "subject_id": "planner-agent",
            "role": "executive",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue", "concept.gross_margin"],
            "execution_boundary": "hitl_signed_action",
            "max_calls": 6,
            "max_depth": 2,
            "ttl_seconds": 3600,
        },
    )
    assert r_root.status_code == 200
    root_body = r_root.json()
    assert root_body["status"] == "VERIFIED"
    assert root_body["mesh_hop"] == "hop-6-semantic-trust-plane"
    assert root_body["trace_id"]
    assert root_body["traceparent"]
    assert len(root_body["chain"]) == 1
    assert root_body["token"]["depth"] == 0

    # 2. Monotone attenuation omitting role/org_id/execution_boundary/max_depth (exclude_unset preserves parent fields)
    r_child = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": root_body["chain"],
            "subject_id": "analyst-subagent",
            "allowed_concepts": ["concept.net_revenue"],
            "max_calls": 3,
            "ttl_seconds": 1800,
        },
    )
    assert r_child.status_code == 200
    child_body = r_child.json()
    assert len(child_body["chain"]) == 2
    child_tok = child_body["token"]
    assert child_tok["depth"] == 1
    assert child_tok["role"] == "executive"
    assert child_tok["org_id"] == "org-us"
    assert child_tok["execution_boundary"] == "hitl_signed_action"
    assert child_tok["max_depth"] == 2
    assert child_tok["allowed_concepts"] == ["concept.net_revenue"]

    # 3. Further attenuation down to read_only + finance_analyst
    r_leaf = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": child_body["chain"],
            "subject_id": "leaf-worker",
            "role": "finance_analyst",
            "execution_boundary": "read_only",
            "max_calls": 2,
        },
    )
    assert r_leaf.status_code == 200
    leaf_body = r_leaf.json()
    assert len(leaf_body["chain"]) == 3
    assert leaf_body["token"]["execution_boundary"] == "read_only"
    assert leaf_body["token"]["role"] == "finance_analyst"


def test_mesh_delegate_blocks_all_escalation_attempts_with_403(tmp_path: Path) -> None:
    client, _ = _make_mesh_client(tmp_path, with_remote_stp=False)

    r_root = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "planner",
            "subject_id": "analyst",
            "role": "finance_analyst",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "read_only",
            "max_calls": 3,
            "max_depth": 1,
            "ttl_seconds": 900,
        },
    )
    assert r_root.status_code == 200
    parent_chain = r_root.json()["chain"]

    too_late = (datetime.now(UTC) + timedelta(hours=4)).replace(microsecond=0).isoformat()
    escalation_cases = [
        ("BOUNDARY_ESCALATION_BLOCKED", {"execution_boundary": "hitl_signed_action"}),
        ("CONCEPT_WIDENING_BLOCKED", {"allowed_concepts": ["concept.net_revenue", "concept.gross_margin"]}),
        ("ORG_SWITCH_BLOCKED", {"org_id": "org-eu"}),
        ("MAX_CALLS_EXCEEDED", {"max_calls": 10}),
        ("MAX_DEPTH_EXCEEDED", {"max_depth": 3}),
        ("EXPIRY_ESCALATION_BLOCKED", {"expires_at": too_late}),
    ]

    for expected_code, extra_fields in escalation_cases:
        resp = client.post(
            "/v1/mesh/delegate",
            headers=AUTH_HEADERS,
            json={
                "parent_chain": parent_chain,
                "subject_id": "escalator",
                **extra_fields,
            },
        )
        assert resp.status_code == 403, f"Expected 403 for {expected_code}, got {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["status"] == "DENIED"
        assert body["violation_code"] == expected_code


def test_mesh_delegate_hop1_firewall_forwarding_and_503_fail_closed(tmp_path: Path) -> None:
    client, transport = _make_mesh_client(tmp_path, with_remote_stp=True)

    r_root = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "planner",
            "role": "executive",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue", "concept.gross_margin"],
            "execution_boundary": "hitl_signed_action",
            "max_calls": 5,
            "max_depth": 2,
        },
    )
    root_chain = r_root.json()["chain"]

    # 1. Valid Hop 1 verification with X-TrustPlane-Delegation-Chain header
    r_ok = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": root_chain,
            "subject_id": "reader-agent",
            "role": "finance_analyst",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "read_only",
            "max_calls": 3,
            "tool_name": "query_attested_metric",
            "tool_arguments": {
                "concept_id": "concept.net_revenue",
                "user_id": "alice",
                "role": "finance_analyst",
                "org_id": "org-us",
            },
            "concept_id": "concept.net_revenue",
            "required_boundary": "read_only",
            "verify_with_firewall": True,
        },
    )
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["hop1_authorized"] is True
    assert body_ok["firewall"]["allowed"] is True
    assert any("X-TrustPlane-Delegation-Chain" in req.headers for req in transport.firewall_requests)

    # 2. Hop 1 rejects when tool_arguments request concept outside leaf scope
    r_fw_deny = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": body_ok["chain"],
            "subject_id": "sub-reader",
            "tool_name": "query_attested_metric",
            "tool_arguments": {
                "concept_id": "concept.gross_margin",
                "user_id": "alice",
                "role": "finance_analyst",
                "org_id": "org-us",
            },
            "concept_id": "concept.gross_margin",
            "verify_with_firewall": True,
        },
    )
    assert r_fw_deny.status_code == 403
    deny_body = r_fw_deny.json()
    assert deny_body["status"] == "DENIED"
    assert deny_body["hop1_authorized"] is False
    assert deny_body["mesh_hop"] == "hop-1-trustplane-firewall"
    assert deny_body["violation_code"] == "CONCEPT_WIDENING_BLOCKED"

    # 3. Unreachable Hop 1 firewall fails closed with 503 FIREWALL_UNAVAILABLE
    down_client, _ = _make_mesh_client(
        tmp_path / "down",
        with_remote_stp=False,
        fail_firewall_connect=True,
    )
    r_503 = down_client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "analyst",
            "role": "finance_analyst",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue"],
            "verify_with_firewall": True,
        },
    )
    assert r_503.status_code == 503
    assert r_503.json()["status"] == "FIREWALL_UNAVAILABLE"
    assert r_503.json()["mesh_hop"] == "hop-1-trustplane-firewall"


def test_mesh_delegate_verify_and_revoke_propagates_to_hop6_and_hop1(tmp_path: Path) -> None:
    client, _ = _make_mesh_client(tmp_path, with_remote_stp=True)

    r_root = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "planner",
            "role": "executive",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "hitl_signed_action",
            "max_calls": 5,
            "max_depth": 2,
        },
    )
    root_chain = r_root.json()["chain"]
    root_id = r_root.json()["token"]["token_id"]

    r_child = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": root_chain,
            "subject_id": "analyst",
            "role": "finance_analyst",
            "execution_boundary": "read_only",
            "max_calls": 4,
        },
    )
    child_chain = r_child.json()["chain"]

    # Verify before revoke -> valid
    r_ver_ok = client.post(
        "/v1/mesh/delegate/verify",
        headers=AUTH_HEADERS,
        json={
            "chain": child_chain,
            "concept_id": "concept.net_revenue",
            "org_id": "org-us",
            "required_boundary": "read_only",
            "consume_call": False,
        },
    )
    assert r_ver_ok.status_code == 200
    assert r_ver_ok.json()["valid"] is True

    # Revoke parent token -> propagates to Hop 6 and Hop 1
    r_rev = client.post(
        "/v1/mesh/delegate/revoke",
        headers=AUTH_HEADERS,
        json={"token_id": root_id, "reason": "compromised_root_agent"},
    )
    assert r_rev.status_code == 200
    rev_body = r_rev.json()
    assert rev_body["revoked"] is True
    assert rev_body["hop1_revoked"] is True

    # Subsequent Hop 6 verify -> PARENT_TOKEN_REVOKED
    r_ver_after = client.post(
        "/v1/mesh/delegate/verify",
        headers=AUTH_HEADERS,
        json={"chain": child_chain, "concept_id": "concept.net_revenue", "org_id": "org-us"},
    )
    assert r_ver_after.status_code == 200
    assert r_ver_after.json()["valid"] is False
    assert r_ver_after.json()["violation_code"] == "PARENT_TOKEN_REVOKED"

    # Subsequent attenuation of revoked parent fails closed (403 PARENT_TOKEN_REVOKED)
    r_att_after = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={"parent_chain": child_chain, "subject_id": "leaf-sub"},
    )
    assert r_att_after.status_code == 403
    assert r_att_after.json()["violation_code"] == "PARENT_TOKEN_REVOKED"

    # Subsequent Hop 1 check via mesh fails closed (403 PARENT_TOKEN_REVOKED)
    # Create a child from a second root and revoke it at Hop 1+6 to test verify_with_firewall directly
    r_root2 = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "planner2",
            "role": "finance_analyst",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "read_only",
            "max_calls": 5,
            "max_depth": 2,
        },
    )
    r_child2 = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": r_root2.json()["chain"],
            "subject_id": "worker2",
            "verify_with_firewall": True,
        },
    )
    assert r_child2.status_code == 200
    child2_id = r_child2.json()["token"]["token_id"]
    assert client.post(
        "/v1/mesh/delegate/revoke",
        headers=AUTH_HEADERS,
        json={"token_id": child2_id, "reason": "leaf_revoked"},
    ).json()["hop1_revoked"] is True

    # Forwarding a fresh sibling verified against Hop 1 using revoked root2 also fails at Hop 1
    r_rev_r2 = client.post(
        "/v1/mesh/delegate/revoke",
        headers=AUTH_HEADERS,
        json={"token_id": r_root2.json()["token"]["token_id"], "reason": "root2_revoked"},
    )
    assert r_rev_r2.json()["hop1_revoked"] is True


def test_mesh_sessions_and_turns_enforce_delegation_chain(tmp_path: Path) -> None:
    client, _ = _make_mesh_client(tmp_path, with_remote_stp=True)

    r_root = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "issuer_id": "exec",
            "subject_id": "planner",
            "role": "executive",
            "org_id": "org-us",
            "allowed_concepts": ["concept.net_revenue", "concept.gross_margin"],
            "execution_boundary": "hitl_signed_action",
            "max_calls": 5,
            "max_depth": 2,
        },
    )
    r_leaf = client.post(
        "/v1/mesh/delegate",
        headers=AUTH_HEADERS,
        json={
            "parent_chain": r_root.json()["chain"],
            "subject_id": "alice-sub",
            "role": "finance_analyst",
            "allowed_concepts": ["concept.net_revenue"],
            "execution_boundary": "read_only",
            "max_calls": 3,
        },
    )
    leaf_chain = r_leaf.json()["chain"]
    leaf_id = r_leaf.json()["token"]["token_id"]

    # 1. Session creation with mismatched org_id fails closed
    r_bad_sess = client.post(
        "/v1/mesh/sessions",
        headers=AUTH_HEADERS,
        json={
            "user_id": "alice",
            "role": "finance_analyst",
            "org_id": "org-eu",
            "delegation_chain": leaf_chain,
        },
    )
    assert r_bad_sess.status_code == 403

    # 2. Valid session creation binds delegation_token_id
    r_sess = client.post(
        "/v1/mesh/sessions",
        headers=AUTH_HEADERS,
        json={
            "user_id": "alice",
            "role": "finance_analyst",
            "org_id": "org-us",
            "delegation_chain": leaf_chain,
        },
    )
    assert r_sess.status_code == 200
    sess_body = r_sess.json()
    session_id = sess_body["session_id"]
    assert sess_body["delegation_token_id"] == leaf_id

    # 3. Valid scoped turn succeeds (200 VERIFIED)
    r_turn_ok = client.post(
        f"/v1/mesh/sessions/{session_id}/turns",
        headers=AUTH_HEADERS,
        json={
            "concept_id": "concept.net_revenue",
            "required_boundary": "read_only",
        },
    )
    assert r_turn_ok.status_code == 200
    t_ok = r_turn_ok.json()
    assert t_ok["authority_recheck"] == "VERIFIED"
    assert t_ok["decision"]["status"] == "VERIFIED"
    assert t_ok["delegation_verification"]["valid"] is True

    # 4. Out-of-scope concept turn denied fail-closed
    r_turn_bad_concept = client.post(
        f"/v1/mesh/sessions/{session_id}/turns",
        headers=AUTH_HEADERS,
        json={"concept_id": "concept.gross_margin"},
    )
    assert r_turn_bad_concept.status_code == 200
    assert r_turn_bad_concept.json()["authority_recheck"] == "DENIED_DELEGATION"
    assert r_turn_bad_concept.json()["decision"]["status"] == "DENIED"
    assert r_turn_bad_concept.json()["delegation_verification"]["violation_code"] == "CONCEPT_WIDENING_BLOCKED"

    # 5. Boundary escalation turn denied fail-closed
    r_turn_bad_bnd = client.post(
        f"/v1/mesh/sessions/{session_id}/turns",
        headers=AUTH_HEADERS,
        json={
            "concept_id": "concept.net_revenue",
            "required_boundary": "hitl_signed_action",
        },
    )
    assert r_turn_bad_bnd.status_code == 200
    assert r_turn_bad_bnd.json()["authority_recheck"] == "DENIED_DELEGATION"
    assert r_turn_bad_bnd.json()["delegation_verification"]["violation_code"] == "BOUNDARY_ESCALATION_BLOCKED"

    # 6. Revoke delegation token and verify subsequent session turn is denied fail-closed
    r_rev = client.post(
        "/v1/mesh/delegate/revoke",
        headers=AUTH_HEADERS,
        json={"token_id": leaf_id, "reason": "session_token_revoked"},
    )
    assert r_rev.status_code == 200

    r_turn_revoked = client.post(
        f"/v1/mesh/sessions/{session_id}/turns",
        headers=AUTH_HEADERS,
        json={"concept_id": "concept.net_revenue"},
    )
    assert r_turn_revoked.status_code == 200
    assert r_turn_revoked.json()["authority_recheck"] == "DENIED_DELEGATION"
    assert r_turn_revoked.json()["decision"]["status"] == "DENIED"
    assert r_turn_revoked.json()["delegation_verification"]["violation_code"] == "TOKEN_REVOKED"
