from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
_STP_REPO = _WORKSPACE_ROOT / "semantic-trust-plane"
_STP_SRC = _STP_REPO / "src"
if str(_STP_SRC) not in sys.path:
    sys.path.insert(0, str(_STP_SRC))

from semantic_trust_plane.compliance_engine import (  # noqa: E402
    ComplianceEngine,
    verify_compliance_bundle,
)

AUTH_HEADERS = {"X-API-Key": "mesh-key-alpha-dev"}


class _ComplianceTransport(httpx.AsyncBaseTransport):
    """Routes outbound HTTP calls for remote vs. unreachable STP compliance tests."""

    def __init__(
        self,
        *,
        remote_bundle: dict[str, Any] | None = None,
        fail_semantic_connect: bool = False,
    ) -> None:
        self.remote_bundle = remote_bundle
        self.fail_semantic_connect = fail_semantic_connect
        self.semantic_requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "semantic.test":
            self.semantic_requests.append(request)
            if self.fail_semantic_connect or self.remote_bundle is None:
                raise httpx.ConnectError("Simulated remote STP unreachable", request=request)
            if request.url.path == "/v1/verify":
                return httpx.Response(200, json={"all_verified": True})
            if request.url.path == "/v1/compliance/certify":
                return httpx.Response(200, json=self.remote_bundle)
            return httpx.Response(404, json={"detail": "Not found"})
        raise httpx.ConnectError(f"Unexpected host {request.url.host}", request=request)


def _make_mesh_client(
    tmp_path: Path,
    *,
    remote_bundle: dict[str, Any] | None = None,
    fail_semantic_connect: bool = True,
) -> tuple[TestClient, _ComplianceTransport]:
    transport = _ComplianceTransport(
        remote_bundle=remote_bundle,
        fail_semantic_connect=fail_semantic_connect,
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


def test_mesh_compliance_auth_validation_and_local_fallback(tmp_path: Path) -> None:
    client, _ = _make_mesh_client(tmp_path, fail_semantic_connect=True)

    # 1. Missing / bad auth -> 401
    r_unauth = client.post("/v1/mesh/compliance/certify", json={})
    assert r_unauth.status_code == 401

    r_bad_key = client.post(
        "/v1/mesh/compliance/certify",
        headers={"X-API-Key": "wrong-key"},
        json={},
    )
    assert r_bad_key.status_code == 401

    # 2. Invalid framework literal -> 422
    r_bad_fw = client.post(
        "/v1/mesh/compliance/certify",
        headers=AUTH_HEADERS,
        json={"frameworks": ["invalid_framework"]},
    )
    assert r_bad_fw.status_code == 422

    # 3. Valid local fallback returns Hop-6 envelope + offline-verified bundle + W3C traceparent
    custom_tp = "00-11112222333344445555666677778888-9999aaaabbbbcccc-01"
    r_ok = client.post(
        "/v1/mesh/compliance/certify",
        headers={**AUTH_HEADERS, "traceparent": custom_tp},
        json={"frameworks": ["eu_ai_act", "soc2_type2", "cfr_part_11"]},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["mesh_hop"] == "hop-6-semantic-trust-plane"
    assert body["mode"] == "local_fallback"
    assert body["mesh_tenant_id"] == "tenant-alpha"
    assert body["traceparent"].startswith("00-11112222333344445555666677778888-")
    assert r_ok.headers.get("traceparent") == body["traceparent"]
    assert body["verified"] is True
    assert body["verification"]["status"] == "VERIFIED"

    ver = verify_compliance_bundle(body, require_provenance=True, verify_html_zero_cdn=True)
    assert ver.valid is True
    assert ver.status == "VERIFIED"


def test_mesh_compliance_not_blocked_by_drift_middleware(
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
    transport = _ComplianceTransport(fail_semantic_connect=True)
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

    # Guarded route (/v1/mesh/semantic/query) MUST short-circuit with 409 DRIFT_BLOCKED
    r_guarded = client.post(
        "/v1/mesh/semantic/query",
        headers=AUTH_HEADERS,
        json={"concept_id": "concept.net_revenue"},
    )
    assert r_guarded.status_code == 409
    assert r_guarded.json()["status"] == "DRIFT_BLOCKED"

    # Compliance audit route MUST NOT be blocked by middleware; returns 200 GAPS_DETECTED
    r_comp = client.post(
        "/v1/mesh/compliance/certify",
        headers=AUTH_HEADERS,
        json={"frameworks": ["soc2_type2", "eu_ai_act"]},
    )
    assert r_comp.status_code == 200
    comp_body = r_comp.json()
    assert comp_body["overall_status"] == "GAPS_DETECTED"
    assert comp_body["verified"] is True
    assert comp_body["matrix"]["total_gaps"] >= 1


def test_mesh_compliance_remote_proxy_via_mocked_httpx(tmp_path: Path) -> None:
    remote_bundle = ComplianceEngine(_STP_REPO).certify(
        frameworks=["eu_ai_act", "cfr_part_11"]
    ).to_dict()
    client, transport = _make_mesh_client(
        tmp_path,
        remote_bundle=remote_bundle,
        fail_semantic_connect=False,
    )

    custom_tp = "00-aaaa1111bbbb2222cccc3333dddd4444-1111222233334444-01"
    r_remote = client.post(
        "/v1/mesh/compliance/certify",
        headers={**AUTH_HEADERS, "traceparent": custom_tp},
        json={"frameworks": ["eu_ai_act", "cfr_part_11"]},
    )
    assert r_remote.status_code == 200
    body = r_remote.json()
    assert body["mode"] == "remote"
    assert body["mesh_hop"] == "hop-6-semantic-trust-plane"
    assert body["verified"] is True
    assert body["bundle_id"] == remote_bundle["bundle_id"]
    assert body["traceparent"].startswith("00-aaaa1111bbbb2222cccc3333dddd4444-")

    certify_reqs = [r for r in transport.semantic_requests if r.url.path == "/v1/compliance/certify"]
    assert len(certify_reqs) == 1
    assert certify_reqs[0].headers.get("traceparent") == body["traceparent"]
    sent = json.loads(certify_reqs[0].content.decode("utf-8"))
    assert sent["frameworks"] == ["eu_ai_act", "cfr_part_11"]
