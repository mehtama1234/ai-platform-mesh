"""Record a live 6-service Playwright walkthrough video and 2x2 storyboard PNG.

Boots all 6 real services via start_live_mesh_stack (with NO_PROXY=127.0.0.1,localhost),
walks smoothly through all 4 steps of the Signal Desk Playbook Studio (~35-45s),
saves docs/media/platform-mesh-walkthrough.webm (< 8 MB), and renders a 2x2 keyframe
storyboard PNG at docs/screenshots/walkthrough-storyboard.png.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from chaos_load_test import _wait_healthy, start_live_mesh_stack  # noqa: E402

MAX_VIDEO_BYTES = 8 * 1024 * 1024  # 8 MB GitHub-friendly limit


def _encode_png_data_uri(path: Path) -> str:
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _render_storyboard_png(
    browser: Any,
    frames: list[tuple[str, str, Path]],
    output_path: Path,
) -> None:
    """Render a 2x2 archival contact-sheet storyboard PNG using Playwright."""
    cards_html: list[str] = []
    for badge, caption, frame_path in frames:
        uri = _encode_png_data_uri(frame_path)
        cards_html.append(
            f"""
            <figure class="card">
              <div class="frame-wrap">
                <img src="{uri}" alt="{badge}" />
              </div>
              <figcaption>
                <span class="badge">{badge}</span>
                <span class="caption">{caption}</span>
              </figcaption>
            </figure>
            """
        )

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1600px;
    height: 1060px;
    background: #f3ede2;
    color: #1f1c18;
    font-family: Georgia, "Times New Roman", serif;
    padding: 28px 32px;
    display: flex;
    flex-direction: column;
    gap: 18px;
  }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    border-bottom: 2px solid #1f1c18;
    padding-bottom: 12px;
  }}
  h1 {{
    font-size: 28px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }}
  h1 em {{
    font-style: italic;
    color: #9a4a22;
  }}
  .meta {{
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 14px;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: #5b5349;
  }}
  .grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    grid-template-rows: 1fr 1fr;
    gap: 20px;
    flex: 1;
    min-height: 0;
  }}
  .card {{
    background: #fbf7f0;
    border: 1.5px solid #2b2620;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }}
  .frame-wrap {{
    flex: 1;
    min-height: 0;
    background: #eae2d3;
    border-bottom: 1px solid #d5cab8;
    overflow: hidden;
  }}
  .frame-wrap img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    object-position: top center;
    display: block;
  }}
  figcaption {{
    padding: 12px 16px;
    display: flex;
    align-items: center;
    gap: 12px;
    background: #fbf7f0;
  }}
  .badge {{
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #fbf7f0;
    background: #9a4a22;
    padding: 4px 9px;
    white-space: nowrap;
  }}
  .caption {{
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 15px;
    color: #1f1c18;
    font-weight: 500;
  }}
</style>
</head>
<body>
  <header>
    <h1>AI Platform Mesh — <em>Live 6-Service Walkthrough Storyboard</em></h1>
    <div class="meta">1440×900 Playwright Capture · 4 Steps · Zero Mocks</div>
  </header>
  <main class="grid">
    {''.join(cards_html)}
  </main>
</body>
</html>
"""
    ctx = browser.new_context(viewport={"width": 1600, "height": 1060}, device_scale_factor=2)
    try:
        page = ctx.new_page()
        page.set_content(html, wait_until="load")
        page.wait_for_timeout(150)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(output_path), full_page=False)
    finally:
        ctx.close()


def record_walkthrough(
    video_output: Path,
    storyboard_output: Path,
) -> dict[str, Any]:
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"

    static_dir = REPO_ROOT / "static"
    video_output.parent.mkdir(parents=True, exist_ok=True)
    storyboard_output.parent.mkdir(parents=True, exist_ok=True)

    stack = start_live_mesh_stack(static_dir=static_dir)
    servers = stack["servers"]
    mesh_url = stack["mesh_url"]

    try:
        async def _wait() -> None:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                await _wait_healthy(client, [s.url for s in servers])

        asyncio.run(_wait())

        from playwright.sync_api import sync_playwright  # lazy import

        with tempfile.TemporaryDirectory(prefix="mesh_walkthrough_") as tmpdir:
            tmp_path = Path(tmpdir)
            raw_video_dir = tmp_path / "video"
            raw_video_dir.mkdir(parents=True, exist_ok=True)

            kf1 = tmp_path / "kf1_overview.png"
            kf2 = tmp_path / "kf2_trylive.png"
            kf3 = tmp_path / "kf3_stress.png"
            kf4 = tmp_path / "kf4_signoff.png"

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    record_video_dir=str(raw_video_dir),
                    record_video_size={"width": 1280, "height": 720},
                )
                page = context.new_page()

                # --- Step 1: Overview ---
                page.goto(mesh_url, wait_until="networkidle")
                page.wait_for_selector('[data-testid="mesh-status-badge"]', timeout=15000)
                page.wait_for_selector('[data-testid="before-after-wipe"]', timeout=10000)
                page.wait_for_timeout(2200)

                # Smoothly sweep Before <-> After RevealPair wipe slider
                slider = page.locator('[data-testid="before-after-wipe"] input[type="range"]').first
                slider.scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                for val in (35, 20, 45, 72, 85, 58):
                    slider.fill(str(val))
                    slider.dispatch_event("input")
                    page.wait_for_timeout(420)

                page.evaluate("() => window.scrollTo({ top: 0, behavior: 'smooth' })")
                page.wait_for_timeout(800)

                # Toggle Technical codes ON, pause, then back to Plain words
                page.click('[data-testid="tech-mode-toggle"]')
                page.wait_for_timeout(2000)
                page.click('[data-testid="tech-mode-toggle"]')
                page.wait_for_timeout(1200)
                page.screenshot(path=str(kf1), full_page=False)

                # --- Step 2: Try Live ---
                page.click('[data-testid="step-nav-2"]')
                page.wait_for_selector('[data-testid="run-stream-btn"]', timeout=10000)
                page.wait_for_timeout(1200)

                # Grounded RAG 5-hop SSE stream
                page.click('[data-testid="preset-rag"]')
                page.wait_for_timeout(400)
                page.click('[data-testid="run-stream-btn"]')
                page.wait_for_selector('[data-testid="citation-callout"]', timeout=20000)
                rag_outcome = (
                    page.get_attribute('[data-testid="exec-outcome-badge"]', "data-outcome") or ""
                )
                assert rag_outcome == "GROUNDED", f"Expected GROUNDED, got {rag_outcome}"
                page.wait_for_timeout(2400)
                page.screenshot(path=str(kf2), full_page=False)

                # OWASP Prompt Injection -> Firewall Block
                page.click('[data-testid="preset-injection"]')
                page.wait_for_timeout(400)
                page.click('[data-testid="run-stream-btn"]')
                page.wait_for_selector('[data-testid="firewall-block-callout"]', timeout=15000)
                fw_outcome = (
                    page.get_attribute('[data-testid="exec-outcome-badge"]', "data-outcome") or ""
                )
                assert fw_outcome == "BLOCKED_BY_FIREWALL", (
                    f"Expected BLOCKED_BY_FIREWALL, got {fw_outcome}"
                )
                page.wait_for_timeout(2200)

                # --- Step 3: Stress Test ---
                page.click('[data-testid="step-nav-3"]')
                page.wait_for_selector('[data-testid="chaos-fault-toggle"]', timeout=10000)
                page.wait_for_timeout(1200)

                # Flip primary upstream 503 fault ON
                page.click('[data-testid="chaos-fault-toggle"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.getAttribute('aria-pressed') === 'true'",
                    timeout=10000,
                )
                page.wait_for_timeout(1200)

                # Run 10-person rush test
                page.click('[data-testid="chaos-burst-btn"]')
                page.wait_for_selector('[data-testid="chaos-burst-results"]', timeout=25000)
                burst_served = page.inner_text('[data-testid="burst-served"]').strip()
                burst_dropped = page.inner_text('[data-testid="burst-dropped"]').strip()
                assert burst_served == "10 of 10", f"Expected 10 of 10, got {burst_served}"
                assert burst_dropped == "0", f"Expected 0 dropped, got {burst_dropped}"
                page.wait_for_timeout(1800)

                # Open Click-Any-Number Provenance Drawer
                page.click('[data-testid="provenance-tile-served"]')
                page.wait_for_selector('[data-testid="provenance-drawer"]', timeout=5000)
                page.wait_for_timeout(2400)
                page.screenshot(path=str(kf3), full_page=False)

                page.click('[data-testid="close-provenance-btn"]')
                page.wait_for_timeout(500)
                # Restore fault OFF
                page.click('[data-testid="chaos-fault-toggle"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.getAttribute('aria-pressed') === 'false'",
                    timeout=10000,
                )
                page.wait_for_timeout(600)

                # --- Step 4: Sign-Off & Learning ---
                page.click('[data-testid="step-nav-4"]')
                page.wait_for_selector('[data-testid="queue-demo-case-btn"]', timeout=10000)
                page.wait_for_timeout(1200)

                page.click('[data-testid="queue-demo-case-btn"]')
                page.wait_for_function(
                    "() => (document.querySelector('[data-testid=\"hitl-case-list\"]')?.options?.length || 0) >= 1",
                    timeout=20000,
                )
                page.wait_for_timeout(1000)

                # Click circular stamp seal -> 0 of 3 -> 1 of 3
                page.click('[data-testid="stamp-seal-clinical_lead"]')
                page.wait_for_timeout(500)
                page.select_option('[data-testid="hitl-decision-select"]', "OVERRIDDEN")
                page.wait_for_timeout(400)
                page.click('[data-testid="stamp-submit-btn"]')
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"signoff-count-header\"]')?.textContent?.includes('1 of 3')",
                    timeout=15000,
                )
                page.wait_for_timeout(1800)

                # Click "Learn from human corrections" to run live DPO flywheel
                page.click('[data-testid="run-flywheel-btn"]')
                page.wait_for_selector('[data-testid="flywheel-result"]', timeout=30000)
                page.wait_for_timeout(2500)
                page.screenshot(path=str(kf4), full_page=False)

                video_handle = page.video
                context.close()

                assert video_handle is not None, "Playwright video handle was None"
                recorded_path = Path(video_handle.path())
                shutil.move(str(recorded_path), str(video_output))

                # Build 2x2 storyboard PNG
                _render_storyboard_png(
                    browser,
                    [
                        (
                            "Step 1 · Overview",
                            "Before/After Wipe + Plain words ↔ Technical codes toggle",
                            kf1,
                        ),
                        (
                            "Step 2 · Try Live",
                            "Live 5-Hop Grounded RAG SSE citations & OWASP Firewall block",
                            kf2,
                        ),
                        (
                            "Step 3 · Stress Test",
                            "Primary 503 outage failover (10/10 served, 0 dropped) + Provenance Drawer",
                            kf3,
                        ),
                        (
                            "Step 4 · Sign-Off & Learning",
                            "3-Role circular stamp seal (1 of 3) + live DPO preference flywheel",
                            kf4,
                        ),
                    ],
                    storyboard_output,
                )
                browser.close()

        size_bytes = video_output.stat().st_size
        if size_bytes > MAX_VIDEO_BYTES:
            raise AssertionError(
                f"Recorded video {video_output} is {size_bytes} bytes (> 8 MB limit)"
            )

        return {
            "video_path": str(video_output.relative_to(REPO_ROOT)),
            "video_size_bytes": size_bytes,
            "video_size_mb": round(size_bytes / (1024 * 1024), 2),
            "storyboard_path": str(storyboard_output.relative_to(REPO_ROOT)),
            "storyboard_size_bytes": storyboard_output.stat().st_size,
            "rag_outcome": rag_outcome,
            "firewall_outcome": fw_outcome,
            "burst_served": burst_served,
            "burst_dropped": int(burst_dropped),
        }
    finally:
        for srv in reversed(servers):
            srv.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record live 6-service Playwright walkthrough video and 2x2 storyboard."
    )
    parser.add_argument(
        "--video-output",
        default="docs/media/platform-mesh-walkthrough.webm",
        help="Output path for recorded .webm video",
    )
    parser.add_argument(
        "--storyboard-output",
        default="docs/screenshots/walkthrough-storyboard.png",
        help="Output path for 2x2 keyframe storyboard PNG",
    )
    args = parser.parse_args(argv)

    video_out = Path(args.video_output)
    if not video_out.is_absolute():
        video_out = REPO_ROOT / video_out
    board_out = Path(args.storyboard_output)
    if not board_out.is_absolute():
        board_out = REPO_ROOT / board_out

    summary = record_walkthrough(video_out, board_out)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
