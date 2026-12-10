"""Tests for cloud deploy manifests (Fly.io, Render, Cloud Run) and smoke_live_url.py."""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import yaml
from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_smoke_module() -> Any:
    script_path = REPO_ROOT / "scripts" / "smoke_live_url.py"
    spec = importlib.util.spec_from_file_location("smoke_live_url", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["smoke_live_url"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_fly_toml_manifest() -> None:
    path = REPO_ROOT / "fly.toml"
    assert path.is_file(), "fly.toml must exist"
    data = tomllib.loads(path.read_text(encoding="utf-8"))

    assert data["app"] == "ai-platform-mesh"
    http_svc = data["http_service"]
    assert http_svc["internal_port"] == 8000
    assert http_svc["auto_stop_machines"] == "stop"
    assert http_svc["min_machines_running"] == 1
    checks = http_svc["checks"]
    assert any(c.get("path") == "/health" for c in checks)
    assert data["env"].get("PLATFORM_MESH_DEMO_MODE") == "true"


def test_render_yaml_blueprint() -> None:
    path = REPO_ROOT / "render.yaml"
    assert path.is_file(), "render.yaml must exist"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    services = data.get("services", [])
    databases = data.get("databases", [])
    assert len(services) >= 1
    assert len(databases) >= 1

    svc = services[0]
    assert svc["name"] == "ai-platform-mesh"
    assert svc["type"] == "web"
    assert svc["runtime"] == "docker"
    assert svc["healthCheckPath"] == "/health"
    assert databases[0]["plan"] == "free"


def test_cloudrun_yaml_manifest() -> None:
    path = REPO_ROOT / "deploy" / "cloudrun.yaml"
    assert path.is_file(), "deploy/cloudrun.yaml must exist"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert data["apiVersion"] == "serving.knative.dev/v1"
    assert data["kind"] == "Service"
    assert data["metadata"]["name"] == "ai-platform-mesh"

    containers = data["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    c = containers[0]
    assert c["ports"][0]["containerPort"] == 8000
    assert c["readinessProbe"]["httpGet"]["path"] == "/health"
    assert c["livenessProbe"]["httpGet"]["path"] == "/health"
    secret_envs = [e for e in c["env"] if "valueFrom" in e and "secretKeyRef" in e["valueFrom"]]
    assert len(secret_envs) >= 2


def test_smoke_live_url_against_testclient(tmp_path: Path) -> None:
    smoke = _load_smoke_module()

    def _mock_downstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-smoke",
                    "choices": [{"message": {"role": "assistant", "content": "Smoke OK."}}],
                    "x_inferlens_backend": "primary-mock",
                },
            )
        return httpx.Response(200, json={"status": "ok"})

    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'smoke.sqlite'}",
        request_timeout_seconds=5.0,
    )
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_downstream))
    app = create_app(config=cfg, http_client=mock_client)

    with TestClient(app) as tc:
        results = smoke.run_smoke_checks(
            "http://testserver",
            api_key="mesh-key-alpha-dev",
            workflow="chat",
            client=tc,
        )

    assert len(results) == 5
    assert all(r.passed for r in results), f"Failed checks: {[r for r in results if not r.passed]}"
    report = smoke.format_report("http://testserver", results)
    assert "5/5 checks passed" in report


def test_smoke_live_url_cli_against_local_server(tmp_path: Path) -> None:
    smoke = _load_smoke_module()
    cfg = MeshConfig(
        database_url=f"sqlite:///{tmp_path / 'smoke_srv.sqlite'}",
        request_timeout_seconds=1.0,
    )
    app = create_app(config=cfg)

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10.0
    port = 0
    while time.time() < deadline:
        if server.started and server.servers:
            sockets = server.servers[0].sockets
            if sockets:
                port = sockets[0].getsockname()[1]
                break
        time.sleep(0.05)

    assert port > 0, "Local uvicorn test server did not bind a port"
    try:
        rc = smoke.main(["--base-url", f"http://127.0.0.1:{port}", "--timeout", "5"])
        assert rc == 0
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
