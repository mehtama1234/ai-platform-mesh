"""Guide UX: the prototype UI is served at /guide/ and its console is wired to this server's own API."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from platform_mesh.api import create_app
from platform_mesh.config import MeshConfig


def _client(tmp_path: Path) -> TestClient:
    cfg = MeshConfig(database_url=f"sqlite:///{tmp_path / 'guide.sqlite'}", request_timeout_seconds=1.0)
    return TestClient(create_app(config=cfg))


def test_guide_pages_are_served(tmp_path: Path) -> None:
    client = _client(tmp_path)
    home = client.get("/guide/")
    assert home.status_code == 200
    assert "Six hops in a row" in home.text
    assert "6-HOP CONTROL PLANE" in home.text
    assert "6 SEMANTIC TRUST PLANE" in home.text
    assert "Five" not in home.text and "5-HOP" not in home.text
    how = client.get("/guide/how.html").text
    assert "six hops" in how and "Semantic trust plane" in how
    for page in ("how.html", "evidence.html", "app.html", "deck.html", "test.html", "data.js", "p.js", "kit/guide-kit.js"):
        assert client.get(f"/guide/{page}").status_code == 200, page
    assert client.get("/guide/fonts/fraunces-400.woff2").headers["content-type"].startswith("font/")


def test_guide_console_targets_real_endpoints(tmp_path: Path) -> None:
    client = _client(tmp_path)
    js = client.get("/guide/data.js").text
    assert "/v1/mesh/execute" in js and "/v1/mesh/chaos/upstream" in js
    assert "/v1/mesh/governed-answer" in js and "HOP 6" in js
    app_html = client.get("/guide/app.html").text
    assert 'value="governed"' in app_html
    # without a key the console must land in its error state, not a fake result
    assert client.post("/v1/mesh/execute", json={"prompt": "hi", "workflow": "chat"}).status_code == 401


def test_guide_does_not_shadow_existing_routes(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/").status_code == 200
