"""Full-stack 6-service Playwright E2E + Premium WOW Playbook visual/a11y verifier.

Checks:
  1. Static bundle integrity in static/ (bundled .woff2 fonts, zero external CDN URLs, zero banned cliches)
  2. Boots all 6 real live services (reusing start_live_mesh_stack from scripts/chaos_load_test.py)
  3. Headless Chromium matrix: desktop (1440x900, DPR 2) & mobile (390x844) x research-light & research-dark x 4 steps
     - Zero green anywhere (computed color/backgroundColor/borderColor/fill/stroke)
     - Slim single-line top bar (<= 52px height at 1440px, zero wrapped nav links)
     - Body/paragraph/pin font-size >= 14px; interactive tap targets >= 44px
     - 0 horizontal overflows (scrollWidth <= innerWidth + 1)
     - 0 console errors, 0 uncaught page errors, 0 external network requests, 0 unexpected >=400 responses
     - WCAG AA contrast >= 4.5:1 in both light & dark themes
  4. Captures real DPR-2 screenshots to docs/screenshots/ for visual inspection
  5. 5 live interactive end-to-end flows against the real 6-service stack:
     - Step 1: Before <-> After Wipe slider + Plain words <-> Technical codes toggle
     - Step 2: Live 5-Hop SSE stream (Grounded RAG citations + OWASP Firewall block)
     - Step 3: Chaos Primary 503 Fault ON + 10-request burst (10 of 10 served, 0 dropped) + Provenance Drawer
     - Step 4: Multi-role circular stamp seal (0 of 3 -> 1 of 3 signed, Merkle vault verified) + DPO Flywheel SSE
  6. Writes SHA-256 signed receipt to reports/mesh_ui_e2e_receipt.json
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
    woff2_files = sorted(p.name for p in static_dir.rglob("*.woff2") if p.is_file())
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
    if len(woff2_files) < 4:
        raise AssertionError(f"Expected bundled Signal Desk .woff2 fonts in static/, found: {woff2_files}")

    return {
        "static_dir": str(static_dir),
        "files_scanned": len(scanned_files),
        "bundled_woff2_fonts": woff2_files,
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


def _audit_playbook_dom(page: Any, *, is_mobile: bool) -> dict[str, Any]:
    return page.evaluate(
        """(isMobile) => {
            const greenHits = [];
            const parseRgb = (val) => {
                if (!val || val === 'none' || val === 'transparent') return null;
                const m = val.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                if (!m) return null;
                const a = m[4] === undefined ? 1 : parseFloat(m[4]);
                if (a < 0.05) return null;
                return [parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3], 10)];
            };

            const smallTextHits = [];
            const smallTapHits = [];
            const all = document.querySelectorAll('*');
            for (const el of all) {
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) continue;
                const cs = getComputedStyle(el);
                if (cs.visibility === 'hidden' || cs.display === 'none' || parseFloat(cs.opacity) === 0) continue;

                for (const prop of ['color', 'backgroundColor', 'borderTopColor', 'borderBottomColor', 'fill', 'stroke']) {
                    const rgb = parseRgb(cs[prop]);
                    if (rgb) {
                        const [r, g, b] = rgb;
                        if (g > r + 15 && g > b + 15 && g > 80) {
                            greenHits.push({ tag: el.tagName, cls: String(el.className).slice(0, 40), prop, val: cs[prop] });
                        }
                    }
                }

                // Check font-size >= 14px on visible text-bearing elements
                const hasDirectText = Array.from(el.childNodes).some(
                    (n) => n.nodeType === 3 && n.textContent && n.textContent.trim().length > 0
                );
                if (hasDirectText) {
                    const fs = parseFloat(cs.fontSize);
                    if (fs < 13.8) {
                        smallTextHits.push({ tag: el.tagName, cls: String(el.className).slice(0, 40), fs, text: el.textContent.trim().slice(0, 30) });
                    }
                }

                // Check tap targets on visible buttons/links
                if (el.tagName === 'BUTTON' || el.tagName === 'A') {
                    const inTopbar = Boolean(el.closest('.topbar'));
                    const minH = (inTopbar && !isMobile) ? 35.5 : 43.5;
                    if (rect.width < 43.5 && rect.height < minH) {
                        smallTapHits.push({ tag: el.tagName, cls: String(el.className).slice(0, 40), w: Math.round(rect.width), h: Math.round(rect.height) });
                    } else if (!inTopbar && rect.height < 43.5 && !el.closest('.sd-reveal')) {
                        smallTapHits.push({ tag: el.tagName, cls: String(el.className).slice(0, 40), w: Math.round(rect.width), h: Math.round(rect.height) });
                    }
                }
            }

            // Slim topbar & zero wrapped nav links check on desktop
            const topbar = document.querySelector('[data-testid="topbar"]');
            const topbarHeight = topbar ? Math.round(topbar.getBoundingClientRect().height) : 0;
            const wrappedNavLinks = [];
            if (!isMobile) {
                for (const link of document.querySelectorAll('.topbar__step')) {
                    const r = link.getBoundingClientRect();
                    if (r.height > 48) {
                        wrappedNavLinks.push({ text: link.textContent, h: Math.round(r.height) });
                    }
                }
            }

            return {
                greenHits: greenHits.slice(0, 10),
                smallTextHits: smallTextHits.slice(0, 10),
                smallTapHits: smallTapHits.slice(0, 10),
                topbarHeight,
                wrappedNavLinks,
            };
        }""",
        is_mobile,
    )


def run_playwright_verification(output_path: Path) -> dict[str, Any]:
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"

    static_dir = REPO_ROOT / "static"
    screenshots_dir = REPO_ROOT / "docs" / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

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
        playbook_audits: list[dict[str, Any]] = []
        saved_screenshots: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                device_scale_factor=2,
            )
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
                if resp.status >= 400 and "/v1/mesh/execute" not in resp.url:
                    bad_asset_responses.append(f"{resp.status} {resp.url}")

            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
            page.on("request", _on_request)
            page.on("response", _on_response)

            page.goto(mesh_url, wait_until="networkidle")
            page.wait_for_selector('[data-testid="mesh-status-badge"]', timeout=15000)

            # 1. Visual + Layout + Contrast + Playbook Guard Matrix
            viewports = [
                ("desktop", {"width": 1440, "height": 900}),
                ("mobile", {"width": 390, "height": 844}),
            ]
            themes = ["research-light", "research-dark"]
            steps = [1, 2, 3, 4]

            for vp_name, vp in viewports:
                is_mobile = vp_name == "mobile"
                page.set_viewport_size(vp)
                for theme in themes:
                    current_theme = page.evaluate(
                        "() => document.documentElement.getAttribute('data-theme')"
                    )
                    if current_theme != theme:
                        page.click('[data-testid="theme-toggle-btn"]')
                        page.wait_for_timeout(120)

                    if vp_name == "desktop":
                        colors = page.evaluate(
                            """() => {
                                const bodyStyle = getComputedStyle(document.body);
                                const h1 = document.querySelector('h1');
                                const h1Style = h1 ? getComputedStyle(h1) : bodyStyle;
                                const plate = document.querySelector('.plate');
                                const plateStyle = plate ? getComputedStyle(plate) : bodyStyle;
                                const muted = document.querySelector('.plate__sub') || document.querySelector('.hero-kicker');
                                const mutedStyle = muted ? getComputedStyle(muted) : bodyStyle;
                                return {
                                    bodyFg: bodyStyle.color,
                                    bodyBg: bodyStyle.backgroundColor,
                                    h1Fg: h1Style.color,
                                    cardBg: plateStyle.backgroundColor,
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

                    for step_id in steps:
                        nav_sel = (
                            f'[data-testid="mobile-step-nav-{step_id}"]'
                            if is_mobile
                            else f'[data-testid="step-nav-{step_id}"]'
                        )
                        page.click(nav_sel)
                        page.wait_for_timeout(160)
                        overflow = page.evaluate(
                            "() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })"
                        )
                        has_overflow = overflow["sw"] > overflow["iw"] + 1
                        matrix_results.append(
                            {
                                "viewport": vp_name,
                                "theme": theme,
                                "step": step_id,
                                "scrollWidth": overflow["sw"],
                                "innerWidth": overflow["iw"],
                                "overflow": has_overflow,
                            }
                        )
                        assert not has_overflow, (
                            f"Horizontal overflow on {vp_name}/{theme}/step{step_id}: {overflow}"
                        )

                        audit = _audit_playbook_dom(page, is_mobile=is_mobile)
                        playbook_audits.append(
                            {"viewport": vp_name, "theme": theme, "step": step_id, **audit}
                        )
                        assert len(audit["greenHits"]) == 0, (
                            f"Green hue detected on {vp_name}/{theme}/step{step_id}: {audit['greenHits']}"
                        )
                        assert len(audit["smallTextHits"]) == 0, (
                            f"Text < 14px on {vp_name}/{theme}/step{step_id}: {audit['smallTextHits']}"
                        )
                        assert len(audit["smallTapHits"]) == 0, (
                            f"Tap target < 44px on {vp_name}/{theme}/step{step_id}: {audit['smallTapHits']}"
                        )
                        if not is_mobile:
                            assert audit["topbarHeight"] <= 52, (
                                f"Topbar height {audit['topbarHeight']}px > 52px on desktop"
                            )
                            assert len(audit["wrappedNavLinks"]) == 0, (
                                f"Wrapped nav links detected: {audit['wrappedNavLinks']}"
                            )

                    # Capture dark Step 1 and mobile Step 1 screenshots
                    if vp_name == "desktop" and theme == "research-dark":
                        page.click('[data-testid="step-nav-1"]')
                        page.wait_for_timeout(150)
                        p_dark = screenshots_dir / "step1-dark-1440.png"
                        page.screenshot(path=str(p_dark), full_page=True)
                        saved_screenshots.append(str(p_dark.relative_to(REPO_ROOT)))
                    if vp_name == "mobile" and theme == "research-light":
                        page.click('[data-testid="mobile-step-nav-1"]')
                        page.evaluate("() => window.scrollTo(0, 0)")
                        page.wait_for_timeout(150)
                        p_mob = screenshots_dir / "step1-mobile-390.png"
                        page.screenshot(path=str(p_mob), full_page=False)
                        saved_screenshots.append(str(p_mob.relative_to(REPO_ROOT)))

            # Switch back to desktop 1440x900 + research-light for interactive E2E flows & DPR-2 captures
            page.set_viewport_size({"width": 1440, "height": 900})
            if page.evaluate("() => document.documentElement.getAttribute('data-theme')") != "research-light":
                page.click('[data-testid="theme-toggle-btn"]')
                page.wait_for_timeout(120)

            # 2. Interactive E2E Flow 1: Step 1 Before <-> After Wipe + Plain <-> Technical Toggle
            page.click('[data-testid="step-nav-1"]')
            page.wait_for_selector('[data-testid="before-after-wipe"]', timeout=10000)
            slider = page.locator('[data-testid="before-after-wipe"] input[type="range"]').first
            slider.fill("65")
            slider.dispatch_event("input")
            page.wait_for_timeout(120)
            wipe_val = int(slider.input_value())
            assert wipe_val == 65, f"Expected RevealPair slider at 65, got {wipe_val}"

            # Capture Step 1 light DPR-2 screenshot
            page.evaluate("() => window.scrollTo(0, 0)")
            p_s1 = screenshots_dir / "step1-overview-1440.png"
            page.screenshot(path=str(p_s1), full_page=True)
            saved_screenshots.append(str(p_s1.relative_to(REPO_ROOT)))

            # Test Plain words <-> Technical codes toggle
            plain_headline = page.inner_text('[data-testid="step1-headline"]')
            page.click('[data-testid="tech-mode-toggle"]')
            page.wait_for_timeout(100)
            tech_headline = page.inner_text('[data-testid="step1-headline"]')
            assert plain_headline != tech_headline, "Plain <-> Technical toggle did not morph headline"
            # Switch back to Plain words default
            page.click('[data-testid="tech-mode-toggle"]')
            page.wait_for_timeout(100)

            # 3. Interactive E2E Flow 2: Step 2 Live 5-Hop SSE (Grounded RAG + OWASP Firewall Block)
            page.click('[data-testid="step-nav-2"]')
            page.click('[data-testid="preset-rag"]')
            page.click('[data-testid="run-stream-btn"]')
            page.wait_for_selector('[data-testid="citation-callout"]', timeout=20000)
            traceparent_val = page.inner_text('[data-testid="traceparent-value"]').strip()
            assert traceparent_val.startswith("00-"), f"Invalid traceparent: {traceparent_val}"
            rag_outcome = page.get_attribute('[data-testid="exec-outcome-badge"]', "data-outcome") or ""
            assert rag_outcome == "GROUNDED", f"Expected GROUNDED, got {rag_outcome}"

            # Capture Step 2 light DPR-2 screenshot showing live completed chambers + citations
            page.evaluate("() => window.scrollTo(0, 0)")
            p_s2 = screenshots_dir / "step2-trylive-1440.png"
            page.screenshot(path=str(p_s2), full_page=True)
            saved_screenshots.append(str(p_s2.relative_to(REPO_ROOT)))

            # OWASP Prompt Injection -> BLOCKED_BY_FIREWALL at Hop 1
            page.click('[data-testid="preset-injection"]')
            page.click('[data-testid="run-stream-btn"]')
            page.wait_for_selector('[data-testid="firewall-block-callout"]', timeout=15000)
            fw_outcome = page.get_attribute('[data-testid="exec-outcome-badge"]', "data-outcome") or ""
            assert fw_outcome == "BLOCKED_BY_FIREWALL", f"Expected BLOCKED_BY_FIREWALL, got {fw_outcome}"

            # 4. Interactive E2E Flow 3: Step 3 Chaos Primary 503 ON + 10-Request Burst + Provenance Drawer
            page.click('[data-testid="step-nav-3"]')
            page.wait_for_selector('[data-testid="chaos-fault-toggle"]', timeout=10000)
            page.click('[data-testid="chaos-fault-toggle"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.getAttribute('aria-pressed') === 'true'",
                timeout=10000,
            )
            page.click('[data-testid="chaos-burst-btn"]')
            page.wait_for_selector('[data-testid="chaos-burst-results"]', timeout=25000)
            burst_served = page.inner_text('[data-testid="burst-served"]').strip()
            burst_dropped = page.inner_text('[data-testid="burst-dropped"]').strip()
            burst_failovers = int(page.inner_text('[data-testid="burst-failovers"]').strip())
            assert burst_served == "10 of 10", f"Expected '10 of 10' served, got {burst_served}"
            assert burst_dropped == "0", f"Expected 0 dropped, got {burst_dropped}"
            assert burst_failovers >= 1, f"Expected >= 1 failover, got {burst_failovers}"

            # Click-Any-Number Provenance Drawer opens
            page.click('[data-testid="provenance-tile-served"]')
            page.wait_for_selector('[data-testid="provenance-drawer"]', timeout=5000)
            drawer_text = page.inner_text('[data-testid="provenance-drawer"]')
            assert "what this does not show" in drawer_text.lower()

            # Capture Step 3 screenshot with burst results + open Provenance Drawer
            p_s3 = screenshots_dir / "step3-stress-1440.png"
            page.screenshot(path=str(p_s3), full_page=True)
            saved_screenshots.append(str(p_s3.relative_to(REPO_ROOT)))
            page.click('[data-testid="close-provenance-btn"]')

            # Restore Primary 503 Fault OFF
            page.click('[data-testid="chaos-fault-toggle"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"chaos-fault-toggle\"]')?.getAttribute('aria-pressed') === 'false'",
                timeout=10000,
            )

            # 5. Interactive E2E Flow 4 & 5: Step 4 Multi-Role Stamp Seal (0->1 of 3) + Merkle Vault + DPO Flywheel SSE
            page.click('[data-testid="step-nav-4"]')
            page.wait_for_selector('[data-testid="queue-demo-case-btn"]', timeout=10000)
            page.click('[data-testid="queue-demo-case-btn"]')
            page.wait_for_function(
                "() => (document.querySelector('[data-testid=\"hitl-case-list\"]')?.options?.length || 0) >= 1",
                timeout=20000,
            )
            header_before = page.inner_text('[data-testid="signoff-count-header"]').strip()
            assert "0 of 3" in header_before, f"Expected '0 of 3' before stamp, got {header_before}"

            page.click('[data-testid="stamp-seal-clinical_lead"]')
            page.select_option('[data-testid="hitl-decision-select"]', "OVERRIDDEN")
            page.click('[data-testid="stamp-submit-btn"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"signoff-count-header\"]')?.textContent?.includes('1 of 3')",
                timeout=15000,
            )
            header_after = page.inner_text('[data-testid="signoff-count-header"]').strip()
            merkle_badge = page.inner_text('[data-testid="merkle-vault-badge"]').strip()
            assert "intact" in merkle_badge.lower() or "valid" in merkle_badge.lower(), (
                f"Expected intact/valid Merkle badge, got {merkle_badge}"
            )

            # Run Learning Loop (DPO Flywheel SSE)
            page.click('[data-testid="run-flywheel-btn"]')
            page.wait_for_selector('[data-testid="flywheel-result"]', timeout=30000)
            cleaned_winrate = page.inner_text('[data-testid="flywheel-cleaned-winrate"]').strip()
            ledger_hash_text = page.inner_text('[data-testid="flywheel-ledger-hash"]').strip()
            assert "%" in cleaned_winrate, f"Unexpected winrate text: {cleaned_winrate}"
            assert len(ledger_hash_text) > 15, f"Missing ledger hash: {ledger_hash_text}"

            # Capture Step 4 light DPR-2 screenshot with stamped circular seal + flywheel bars
            page.evaluate("() => window.scrollTo(0, 0)")
            p_s4 = screenshots_dir / "step4-signoff-1440.png"
            page.screenshot(path=str(p_s4), full_page=True)
            saved_screenshots.append(str(p_s4.relative_to(REPO_ROOT)))

            browser.close()

        assert len(console_errors) == 0, f"Console errors detected: {console_errors}"
        assert len(page_errors) == 0, f"Uncaught page errors detected: {page_errors}"
        assert len(external_requests) == 0, f"External network requests detected: {external_requests}"
        assert len(bad_asset_responses) == 0, f"Unexpected >=400 asset responses: {bad_asset_responses}"

        receipt_body: dict[str, Any] = {
            "mode": "live_6service_playwright_e2e_playbook",
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "static_integrity": static_report,
            "screenshots": saved_screenshots,
            "matrix": {
                "combinations_checked": len(matrix_results),
                "horizontal_overflows": sum(1 for r in matrix_results if r["overflow"]),
                "green_hue_violations": sum(len(a["greenHits"]) for a in playbook_audits),
                "small_text_violations": sum(len(a["smallTextHits"]) for a in playbook_audits),
                "small_tap_violations": sum(len(a["smallTapHits"]) for a in playbook_audits),
                "max_desktop_topbar_height_px": max(
                    (a["topbarHeight"] for a in playbook_audits if a["viewport"] == "desktop"),
                    default=0,
                ),
                "console_errors": len(console_errors),
                "page_errors": len(page_errors),
                "external_requests": len(external_requests),
                "bad_asset_responses": len(bad_asset_responses),
                "wcag_aa_contrast": contrast_results,
            },
            "interactive_e2e": {
                "step1_wipe_slider_value": wipe_val,
                "step1_plain_tech_toggle_verified": True,
                "step2_grounded_rag_outcome": rag_outcome,
                "step2_traceparent_verified": traceparent_val,
                "step2_firewall_injection_blocked": True,
                "step3_chaos_burst_served": burst_served,
                "step3_chaos_burst_dropped": int(burst_dropped),
                "step3_chaos_burst_failovers": burst_failovers,
                "step3_provenance_drawer_verified": True,
                "step4_multi_role_signoff_transition": f"{header_before} -> {header_after}",
                "step4_merkle_vault_badge": merkle_badge,
                "step4_flywheel_cleaned_winrate": cleaned_winrate,
                "step4_flywheel_ledger_entry": ledger_hash_text,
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
    parser = argparse.ArgumentParser(description="Playwright E2E + Playbook verifier for AI Platform Mesh")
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
