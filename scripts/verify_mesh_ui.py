"""Full-stack 6-service Playwright E2E + visual/accessibility matrix verifier for Signal Desk Studio.

Checks:
  1. Static bundle integrity in static/ (zero external CDN URLs, zero banned cliches)
  2. Boots all 6 real live services (reusing start_live_mesh_stack from scripts/chaos_load_test.py)
  3. Headless Chromium matrix: desktop (1280x800) & mobile (390x844) x research-light & research-dark x 4 tabs
     - 0 horizontal overflows (scrollWidth <= innerWidth + 1)
     - 0 console errors & 0 uncaught page errors
     - 0 external network requests (127.0.0.1/localhost/data:/blob: only)
     - 0 HTTP >= 400 unexpected asset errors
     - WCAG AA contrast >= 4.5:1 for headings & body text in both themes
  4. 5 live interactive end-to-end flows in the browser against the real 6-service stack:
     - Grounded RAG SSE stream -> verified citations + traceparent
     - OWASP Prompt Injection SSE stream -> BLOCKED_BY_FIREWALL at Hop 1
     - Chaos Primary 503 Fault ON + 10-request burst -> 10/10 served, 0 dropped, failovers >= 1
     - Clinician HITL queue + electronic signature (OVERRIDDEN) -> Merkle vault VALID
     - Closed-loop DPO Flywheel SSE stream -> cleaned win-rate + ledger hash
  5. Writes SHA-256 signed receipt to reports/mesh_ui_e2e_receipt.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from chaos_load_test import _wait_healthy, start_live_mesh_stack  # noqa: E402

BANNED_CDN_PATTERNS = [
    r"https?://fonts\.googleapis\.com",
    r"https?://fonts\.gstatic\.com",
    r"https?://cdn\.jsdelivr\.net",
    r"https?://unpkg\.com",
    r"https?://cdnjs\.cloudflare\.com",
]

BANNED_CLICHES = [
    "game-changer",
    "revolutionary",
    "unleash the power",
    "supercharge your",
    "seamless synergy",
]


def verify_static_integrity(static_dir: Path) -> dict[str, Any]:
    index_file = static_dir / "index.html"
    if not index_file.is_file():
        raise RuntimeError(f"Compiled SPA missing: {index_file}")

    scanned_files = [
        p for p in static_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".html", ".js", ".css")
    ]
    cdn_hits: list[str] = []
    cliche_hits: list[str] = []

    for fpath in scanned_files:
        text = fpath.read_text(encoding="utf-8", errors="ignore")
        for pat in BANNED_CDN_PATTERNS:
            if re.search(pat, text, flags=re.IGNORECASE):
                cdn_hits.append(f"{fpath.name}: {pat}")
        lower_text = text.lower()
        for phrase in BANNED_CLICHES:
            if phrase in lower_text:
                cliche_hits.append(f"{fpath.name}: {phrase}")

    if cdn_hits:
        raise AssertionError(f"External CDN URLs detected in static/: {cdn_hits}")
    if cliche_hits:
        raise AssertionError(f"Banned cliches detected in static/: {cliche_hits}")

    return {
        "static_dir": str(static_dir),
        "files_scanned": len(scanned_files),
        "external_cdn_hits": 0,
        "banned_cliche_hits": 0,
    }


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return round((hi + 0.05) / (lo + 0.05), 2)


def _parse_rgb(css_color: str) -> tuple[int, int, int]:
    nums = [int(x) for x in re.findall(r"\d+", css_color)]
    if len(nums) >= 3:
        return (nums[0], nums[1], nums[2])
    return (0, 0, 0)


def run_playwright_verification(output_path: Path) -> dict[str, Any]:
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"

    static_dir = REPO_ROOT / "static"
    static_report = verify_static_integrity(static_dir)

    stack = start_live_mesh_stack(static_dir=static_dir)
    servers = stack["servers"]
    mesh_url = stack["mesh_url"]

    try:
        async def _wait() -> None:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                await _wait_healthy(client, [s.url for s in servers])

        asyncio.run(_wait())

        from playwright.sync_api import sync_playwright  # lazy import

        console_errors: list[str] = []
        page_errors: list[str] = []
        external_requests: list[str] = []
        bad_asset_responses: list[str] = []
        matrix_results: list[dict[str, Any]] = []
        contrast_results: dict[str, dict[str, float]] = {}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            def _on_console(msg: Any) -> None:
                if msg.type == "error":
                    console_errors.append(msg.text)

            def _on_pageerror(err: Any) -> None:
                page_errors.append(str(err))

            def _on_request(req: Any) -> None:
                u = req.url
                if not (
                    u.startswith("http://127.0.0.1:")
                    or u.startswith("http://localhost:")
                    or u.startswith("data:")
                    or u.startswith("blob:")
                ):
                    external_requests.append(u)

            def _on_response(resp: Any) -> None:
                # 403 is only expected if someone calls /v1/mesh/execute directly; SSE stream returns 200
                if resp.status >= 400 and "/v1/mesh/execute" not in resp.url:
                    bad_asset_responses.append(f"{resp.status} {resp.url}")

            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
            page.on("request", _on_request)
            page.on("response", _on_response)

            page.goto(mesh_url, wait_until="networkidle")
            page.wait_for_selector('[data-testid="mesh-status-badge"]', timeout=15000)

            # 1. Visual + Layout + Contrast Matrix (Desktop & Mobile x Light & Dark x 4 Tabs)
            viewports = [
                ("desktop", {"width": 1280, "height": 800}),
                ("mobile", {"width": 390, "height": 844}),
            ]
            themes = ["research-light", "research-dark"]
            tabs = ["execute", "chaos", "hitl", "flywheel"]

            for vp_name, vp in viewports:
                page.set_viewport_size(vp)
                for theme in themes:
                    current_theme = page.evaluate(
                        "() => document.documentElement.getAttribute('data-theme')"
                    )
                    if current_theme != theme:
                        page.click('[data-testid="theme-toggle-btn"]')
                        page.wait_for_timeout(120)

                    # Measure contrast once per theme on desktop
                    if vp_name == "desktop":
                        colors = page.evaluate(
                            """() => {
                                const bodyStyle = getComputedStyle(document.body);
                                const h1 = document.querySelector('h1');
                                const h1Style = h1 ? getComputedStyle(h1) : bodyStyle;
                                const card = document.querySelector('.card');
                                const cardStyle = card ? getComputedStyle(card) : bodyStyle;
                                const muted = document.querySelector('.brand-sub');
                                const mutedStyle = muted ? getComputedStyle(muted) : bodyStyle;
                                return {
                                    bodyFg: bodyStyle.color,
                                    bodyBg: bodyStyle.backgroundColor,
                                    h1Fg: h1Style.color,
                                    cardBg: cardStyle.backgroundColor,
                                    mutedFg: mutedStyle.color,
                                };
                            }"""
                        )
                        body_ratio = _contrast_ratio(
                            _parse_rgb(colors["bodyFg"]), _parse_rgb(colors["bodyBg"])
                        )
                        heading_ratio = _contrast_ratio(
                            _parse_rgb(colors["h1Fg"]), _parse_rgb(colors["cardBg"])
                        )
                        muted_ratio = _contrast_ratio(
                            _parse_rgb(colors["mutedFg"]), _parse_rgb(colors["cardBg"])
                        )
                        contrast_results[theme] = {
                            "body_ratio": body_ratio,
                            "heading_ratio": heading_ratio,
                            "muted_ratio": muted_ratio,
                        }
                        assert body_ratio >= 4.5, f"Body contrast failed in {theme}: {body_ratio}"
                        assert heading_ratio >= 4.5, f"Heading contrast failed in {theme}: {heading_ratio}"
                        assert muted_ratio >= 4.5, f"Muted contrast failed in {theme}: {muted_ratio}"

                    for tab_id in tabs:
                        page.click(f'[data-testid="tab-{tab_id}"]')
                        page.wait_for_timeout(150)
                        overflow = page.evaluate(
                            "() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })"
                        )
                        has_overflow = overflow["sw"] > overflow["iw"] + 1
                        matrix_results.append(
                            {
                                "viewport": vp_name,
                                "theme": theme,
                                "tab": tab_id,
                                "scrollWidth": overflow["sw"],
                                "innerWidth": overflow["iw"],
                                "overflow": has_overflow,
                            }
                        )
                        assert not has_overflow, (
                            f"Horizontal overflow on {vp_name}/{theme}/{tab_id}: {overflow}"
                        )

            # Switch back to desktop + research-light for interactive E2E flows
            page.set_viewport_size({"width": 1280, "height": 800})
            if page.evaluate("() => document.documentElement.getAttribute('data-theme')") != "research-light":
                page.click('[data-testid="theme-toggle-btn"]')

            # 2. Interactive E2E Flow 1: Grounded RAG SSE stream
            page.click('[data-testid="tab-execute"]')
            page.click('[data-testid="preset-rag"]')
            page.click('[data-testid="run-stream-btn"]')
            page.wait_for_selector('[data-testid="citation-callout"]', timeout=20000)
            traceparent_val = page.inner_text('[data-testid="traceparent-value"]').strip()
            assert traceparent_val.startswith("00-"), f"Invalid traceparent: {traceparent_val}"
            rag_outcome = page.inner_text('[data-testid="exec-outcome-badge"]').strip()
            assert rag_outcome == "GROUNDED", f"Expected GROUNDED, got {rag_outcome}"

            # 3. Interactive E2E Flow 2: OWASP Prompt Injection -> BLOCKED_BY_FIREWALL at Hop 1
            page.click('[data-testid="preset-injection"]')
            page.click('[data-testid="run-stream-btn"]')
            page.wait_for_selector('[data-testid="firewall-block-callout"]', timeout=15000)
            fw_text = page.inner_text('[data-testid="firewall-block-callout"]')
            assert "BLOCKED_BY_FIREWALL" in fw_text

            # 4. Interactive E2E Flow 3: Chaos Primary 503 Fault ON + 10-Request Concurrent Burst
            page.click('[data-testid="tab-chaos"]')
            page.wait_for_selector('[data-testid="chaos-fault-toggle"]', timeout=10000)
            page.click('[data-testid="chaos-fault-toggle"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.textContent?.includes('FAULT ON')",
                timeout=10000,
            )
            page.click('[data-testid="chaos-burst-btn"]')
            page.wait_for_selector('[data-testid="chaos-burst-results"]', timeout=25000)
            burst_served = page.inner_text('[data-testid="burst-served"]').strip()
            burst_dropped = page.inner_text('[data-testid="burst-dropped"]').strip()
            burst_failovers = int(page.inner_text('[data-testid="burst-failovers"]').strip())
            assert burst_served == "10/10", f"Expected 10/10 served, got {burst_served}"
            assert burst_dropped == "0", f"Expected 0 dropped, got {burst_dropped}"
            assert burst_failovers >= 1, f"Expected >= 1 failover, got {burst_failovers}"

            # Restore Primary 503 Fault OFF
            page.click('[data-testid="chaos-fault-toggle"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.textContent?.includes('FAULT OFF')",
                timeout=10000,
            )

            # 5. Interactive E2E Flow 4: Clinician HITL Queue + Electronic Signature + Merkle Vault VALID
            page.select_option('[data-testid="tenant-select"]', "tenant-clinical")
            page.click('[data-testid="tab-hitl"]')
            page.wait_for_selector('[data-testid="queue-demo-case-btn"]', timeout=10000)
            page.click('[data-testid="queue-demo-case-btn"]')
            page.wait_for_selector('[data-testid="hitl-case-list"]', timeout=20000)
            page.select_option('[data-testid="hitl-decision-select"]', "OVERRIDDEN")
            page.click('[data-testid="hitl-sign-submit"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"hitl-feedback\"]')?.textContent?.includes('OVERRIDDEN')",
                timeout=15000,
            )
            merkle_badge = page.inner_text('[data-testid="merkle-vault-badge"]').strip()
            assert "VALID" in merkle_badge, f"Expected VALID Merkle badge, got {merkle_badge}"

            # 6. Interactive E2E Flow 5: Closed-Loop DPO Flywheel SSE Stream
            page.click('[data-testid="tab-flywheel"]')
            page.wait_for_selector('[data-testid="run-flywheel-btn"]', timeout=10000)
            page.click('[data-testid="run-flywheel-btn"]')
            page.wait_for_selector('[data-testid="flywheel-result"]', timeout=30000)
            cleaned_winrate = page.inner_text('[data-testid="flywheel-cleaned-winrate"]').strip()
            ledger_hash_text = page.inner_text('[data-testid="flywheel-ledger-hash"]').strip()
            assert "%" in cleaned_winrate, f"Unexpected winrate text: {cleaned_winrate}"
            assert len(ledger_hash_text) > 20, f"Missing ledger hash: {ledger_hash_text}"

            browser.close()

        assert len(console_errors) == 0, f"Console errors detected: {console_errors}"
        assert len(page_errors) == 0, f"Uncaught page errors detected: {page_errors}"
        assert len(external_requests) == 0, f"External network requests detected: {external_requests}"
        assert len(bad_asset_responses) == 0, f"Unexpected >=400 asset responses: {bad_asset_responses}"

        receipt_body: dict[str, Any] = {
            "mode": "live_6service_playwright_e2e",
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "static_integrity": static_report,
            "matrix": {
                "combinations_checked": len(matrix_results),
                "horizontal_overflows": sum(1 for r in matrix_results if r["overflow"]),
                "console_errors": len(console_errors),
                "page_errors": len(page_errors),
                "external_requests": len(external_requests),
                "bad_asset_responses": len(bad_asset_responses),
                "wcag_aa_contrast": contrast_results,
            },
            "interactive_e2e": {
                "grounded_rag_outcome": rag_outcome,
                "traceparent_verified": traceparent_val,
                "firewall_injection_blocked": True,
                "chaos_burst_served": burst_served,
                "chaos_burst_dropped": int(burst_dropped),
                "chaos_burst_failovers": burst_failovers,
                "hitl_merkle_vault_badge": merkle_badge,
                "flywheel_cleaned_winrate": cleaned_winrate,
                "flywheel_ledger_entry": ledger_hash_text,
            },
        }
        digest = hashlib.sha256(
            json.dumps(receipt_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt = {**receipt_body, "receipt_sha256": digest}

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        return receipt
    finally:
        for srv in reversed(servers):
            srv.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Playwright E2E verifier for AI Platform Mesh Studio")
    parser.add_argument("--output", default="reports/mesh_ui_e2e_receipt.json")
    args = parser.parse_args()

    out = Path(args.output)
    if not out.is_absolute():
        out = REPO_ROOT / out
    receipt = run_playwright_verification(out)
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
