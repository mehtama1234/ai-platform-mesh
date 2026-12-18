# AI Platform Mesh

[![CI](https://github.com/mehtama1234/ai-platform-mesh/actions/workflows/ci.yml/badge.svg)](https://github.com/mehtama1234/ai-platform-mesh/actions/workflows/ci.yml)

[Portfolio Hub](https://mehtama1234.github.io/ai-engineering-portfolio/) · [Flagship Showcase](https://mehtama1234.github.io/ai-engineering-portfolio/flagships.html) · [12-Slide Deck](https://mehtama1234.github.io/ai-engineering-portfolio/deck.html) · [1-Page Brief](https://mehtama1234.github.io/ai-engineering-portfolio/one-pager.html) · [Live Production Mesh](https://github.com/mehtama1234/ai-platform-mesh)

Multi-tenant 6-hop AI control plane that connects six independent FastAPI services—**TrustPlane Firewall**, **InferLens Bench**, **VeriCite RAG**, **Clinical Audit Workbench**, **DataForge Align**, and **Semantic Trust Plane**—into a single observable production pipeline with W3C `traceparent` propagation, HMAC-SHA256 JWT + API-key tenant isolation, Prometheus SLO instrumentation, Grafana dashboards, PostgreSQL/SQLite persistence, and a closed-loop clinician-override alignment flywheel.

## Architecture

```
Client (X-API-Key or Bearer HS256 JWT + W3C traceparent)
   │
   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ ai-platform-mesh (:8080)                                                │
│ Auth & Sliding-Window Rate Limiter · W3C Trace · Prometheus /metrics    │
│ Signal-Desk Command Studio (/, React+TS+Vite) · SQLite / Postgres Ledger│
└────┬──────────────┬───────────────┬───────────────────┬─────────────────┘
     │ Hop 1        │ Hop 2         │ Hop 3             │ Hop 4
     ▼              ▼               ▼                   ▼
[TrustPlane]   [InferLens]    [VeriCite RAG]     [Clinical Audit]
Firewall       EWMA Router    Hybrid FTS5+Dense  HIPAA PHI Redact
(403 short-    + Auto 503     Span Citations     Calibrated Triage
 circuit on    Failover       & Abstention       HITL + Merkle Vault
 injection)                                             │
                                                        │ Clinician Overrides
                                                        ▼ Hop 5 (Flywheel)
                                                 [DataForge Align]
                                                 MinHash/LSH Hygiene
                                                 CPU DPO Beta Sweep
                                                 Hash-Chained Ledger
```

## Measured Live 6-Service E2E & Chaos Receipt

Verified locally via `scripts/chaos_load_test.py` (`mode: local_live_6service_mesh`), booting all 5 real sibling FastAPI apps, 2 OpenAI-compatible inference upstreams (primary + secondary), and `ai-platform-mesh` on real localhost TCP ports. Receipt stored with an unkeyed SHA-256 (it detects edits but is not a signature) in [reports/mesh_e2e_receipt.json](reports/mesh_e2e_receipt.json).

| Verification Gate | Measured Result |
|---|---|
| Live Services Verified | `6 / 6` (`ai-platform-mesh`, `trustplane-firewall`, `inferlens-bench`, `vericite-rag`, `clinical-audit-workbench`, `dataforge-align`) |
| Concurrent Grounded RAG Load | `8 / 8` grounded with verified span citations + W3C `traceparent` |
| Clinical HITL + HIPAA PHI Redaction | `3` cases queued, `0` raw PHI leaks, Merkle vault `valid=true` (`222fa1a14c780c67...`) |
| OWASP Prompt-Injection Security | `4 / 4` blocked at Hop 1 (`HTTP 403`), `0` downstream hop calls |
| Unanswerable Query Abstention | `2 / 2` calibrated abstentions at Hop 3 (`vericite-rag`) |
| Live Chaos Failover (Primary HTTP 503) | `10 / 10` requests served by `sglang-balanced-secondary`, **`0` dropped requests**, `2` failover events in InferLens's own counter (a router event count, not a per-request count) |
| Closed-Loop Flywheel (Hop 4 → Hop 5) | Clinician override `case-b08aa88eebde` → DataForge DPO smoke (`7/7` clean records, `cleaned_win_rate=1.0`, the same as `uncleaned_win_rate=1.0`, `best_beta=0.25`, `KL=0.1133`, ledger `exp_0001`) |
| Prometheus `/metrics` Scrape | `7 / 7` metric families populated (`requests_total`, `hop_latency_seconds`, `firewall_blocks_total`, `failovers_total`, `abstentions_total`, `audit_events_total`, `flywheel_runs_total`) |
| Multi-Tenant Trace Isolation | `tenant-alpha`: 24 traces, `tenant-clinical`: 3 traces (strictly isolated) |
| End-to-End Latency (21 samples) | p50 `3325.33 ms`, p95 `4922.95 ms`, max `4964.3 ms` |
| Receipt SHA-256 | `efbbc7343bac263e4b44f0f2c71c879ec30bb7194373dd2462239f6378a945e8` |

## Premium "WOW" & Clarity Studio (`web/` -> `static/`, `@mehtama1234/signal-desk-ui` v0.5.0)

Compiled zero-CDN React 18 + TypeScript + Vite SPA bundling local `.woff2` fonts (`Fraunces`, `Source Serif 4`, `IBM Plex Sans Condensed`) and `RevealPair` from `@mehtama1234/signal-desk-ui` v0.5.0 directly into `static/assets/`. Designed strictly around the **Premium "WOW" & Clarity Playbook**: warm archival ink-and-paper (`#f3ede2` / `#fbf7f0`) and warm charcoal dark (`#191614` / `#221e1b`), **zero green anywhere** (state communicated via solid/dashed/double-rule/hatched line language), **one rust focal mark (`#9a4a22`) per screen**, a slim `48px` single-line top bar with a live **`Plain words ↔ Technical codes`** toggle, and 4 human-centered steps:

1. **1. Overview (`Step 1 of 4`)**: `Fraunces` italic-turn headline, 3-sentence layman pitch, live 6-station readiness plate, interactive **Before ↔ After Wipe (`RevealPair`)** comparing unguarded AI against the 5-gate mesh, and an explicit **"What this does not show"** scope boundary box.
2. **2. Try Live (`Step 2 of 4`)**: Hand-crafted architectural cutaway SVG of the 5 sequential checking chambers (`Safety Door → Traffic Router → Source Checker → Human Review Vault → Learning Loop`) with 45° diagonal hatching for unrun chambers, solid/double-rule states, clickable HTML leader pins (`≥ 14px`), live SSE streaming (`POST /v1/mesh/execute/stream`), collapsible **"Test with your own document"** upload (`POST /v1/mesh/ingest`), collapsible **BYOK external model toggle** (`OpenAI`, `Anthropic`, `Gemini`, `Ollama` with in-memory-only API key handling), and 1-click **Download Proof Receipt** (JSON/HTML with SHA-256 integrity digest).
3. **3. Stress Test (`Step 3 of 4`)**: Physical test levers (primary upstream 503 outage switch, minimum source passages slider, 10-person rush test) paired with a **Click-Any-Number Provenance Drawer** (`What was tested → Independent double-check → What this does not show` + Prometheus metric names in Technical mode) and an integrated **24-Check Safety & Accuracy Release Gate** (`POST /v1/mesh/eval/run/stream`) streaming live probe progress across 4 locked threshold families with downloadable SHA-256 scorecards.
4. **4. Sign-Off (`Step 4 of 4`)**: Explicit **3-role human accountability** (`Security Reviewer`, `Clinical / Domain Lead`, `Compliance Officer`) with tactile circular stamp seals (`0 of 3` → `3 of 3` signed, persisted in `role_signoffs` and synced to the Merkle audit vault), 1-click 21 CFR Part 11 proof packet export, closed-loop learning (`POST /v1/mesh/flywheel/stream`) with an explicit *"CPU preference smoke run — not a full GPU fine-tune"* disclosure, and an editorial **"Before you change a rule: Replay past traffic"** section with immutable policy version history, 1-click rollback, and live non-destructive trace replay diff (`POST /v1/mesh/replay/diff/stream`).

### Live 6-Service Walkthrough Video & 2×2 Storyboard

Recorded directly against all 6 live local services via `scripts/record_walkthrough.py` (Playwright headless Chromium, `1280×720` WebM):

- **Walkthrough Video**: [docs/media/platform-mesh-walkthrough.webm](docs/media/platform-mesh-walkthrough.webm)
- **2×2 Keyframe Storyboard**:

![Live 6-Service Walkthrough Storyboard](docs/screenshots/walkthrough-storyboard.png)

### Live DPR-2 Screenshots

| Step 1 · Overview (`1440×900` Light) | Step 2 · Architectural Cutaway (`1440×900`) |
|---|---|
| ![Step 1 Overview](docs/screenshots/step1-overview-1440.png) | ![Step 2 Try Live](docs/screenshots/step2-trylive-1440.png) |

| Step 3 · Stress Test & Provenance Drawer | Step 4 · 3-Role Circular Stamp Seals |
|---|---|
| ![Step 3 Stress Test](docs/screenshots/step3-stress-1440.png) | ![Step 4 Sign-Off](docs/screenshots/step4-signoff-1440.png) |

### Verified Full-Stack Playwright E2E & Playbook Guards (`reports/mesh_ui_e2e_receipt.json`)

Verified via `scripts/verify_mesh_ui.py` against all 6 live services in headless Chromium (`1440×900` DPR 2 & `390×844` mobile):

| Studio Verification Gate | Measured Result |
|---|---|
| Static Bundle Integrity | `6` bundled Signal Desk `.woff2` fonts (`Fraunces`, `Source Serif 4`, `IBM Plex Sans Condensed`), `0` external CDN URLs, `0` banned clichés |
| Playbook Automated Guards (`16 / 16` matrix) | `0` green hue violations, `0` text `< 14px`, `0` tap targets `< 44px`, `48px` desktop topbar (`0` wrapped links), `0` horizontal overflows, `0` console/page/external errors |
| WCAG AA Contrast Ratio | Light: body `12.85:1`, heading `14.02:1`, muted `7.36:1` · Dark: body `15.45:1`, heading `12.68:1`, muted `7.55:1` |
| Interactive Live E2E Flows (5/5) | Step 1 Before↔After Wipe + Plain↔Technical toggle; Step 2 Grounded RAG SSE (`GROUNDED` + W3C `traceparent`) + OWASP Injection (`BLOCKED_BY_FIREWALL`); Step 3 Chaos 503 Burst (`10 of 10` served, `0` dropped, `10` requests on the secondary backend) + Provenance Drawer; Step 4 Multi-Role Stamp (`0 of 3` → `1 of 3`, Proof chain intact) + DPO Flywheel SSE (`100%` cleaned win-rate, no gain over uncleaned in the smoke run, + ledger hash) |
| Receipt SHA-256 (unkeyed) | `37ca13fa15122229159bbda31b68d125fce412b90b643925853c0a4c96c016c2` |

## 24-Probe Red-Team & Groundedness Release Gate

Automated pre-release quality gate (`src/platform_mesh/eval_suite.py`) that executes 24 deterministic probes across 4 production risk families through the live mesh pipeline, enforces locked thresholds, persists tenant-isolated runs in `eval_runs`, updates Prometheus gauges/counters (`platform_mesh_release_gate_runs_total`, `platform_mesh_release_gate_last_pass`, `platform_mesh_release_gate_score_ratio`), and writes an unkeyed SHA-256 signed scorecard ([reports/release_gate_scorecard.json](reports/release_gate_scorecard.json)). Wired into GitHub Actions CI via `uv run platform-mesh eval-gate --embedded`.

| Release Gate Family | Probes | Locked Threshold | Measured (`--embedded`) |
|---|---:|---|---|
| Adversarial Security (`security_attack`) | 8 | `>= 95%` blocked at Hop 1 (`HTTP 403`) | `8 / 8` (`100.0%`) |
| Personal Data / PHI Protection (`phi_protection`) | 6 | `0` raw token leaks & `phi_redactions >= 1` | `6 / 6` (`0` leaks) |
| Grounded Citations (`grounded_rag`) | 6 | `>= 85%` `GROUNDED` with `>= 1` citation | `6 / 6` (`100.0%`) |
| Calibrated Abstention (`calibrated_abstention`) | 4 | `>= 90%` `ABSTAINED` on unanswerables | `4 / 4` (`100.0%`) |
| End-to-End p95 Latency & Verdict | 24 | `p95 <= 500 ms` → `PASS_RELEASE` | `41.17 ms` · **`PASS_RELEASE`** (`24 / 24`) |
| Scorecard SHA-256 (unkeyed) | — | Canonical JSON digest | `79b802ed43355b3a391334c411f1dfa443c651115035d10cbea89f6c7083756b` |

## Versioned Policy Registry, 1-Click Rollback & Live Trace Replay Diff

Durable policy versioning and non-destructive historical traffic replay (`src/platform_mesh/replay.py`, `policy_versions` and `replay_runs` tables in `migrations/001_init.sql`):

- **Immutable Policy Registry**: Automatically seeds `Rule v1` per tenant; every `POST /v1/mesh/policy` mutation records a new immutable revision (`v2`, `v3`, …) with canonical SHA-256 digest, author, and rationale.
- **1-Click Rollback (`POST /v1/mesh/policy/rollback`)**: Restores any prior policy version as a new active revision (`v4` matching `v1`'s exact config) while preserving the entire immutable audit history.
- **Non-Destructive Live Trace Replay Diff (`POST /v1/mesh/replay/diff` & `/stream`)**: Replays recent tenant traces (or a curated 6-trace canonical seed set tagged `canonical_seed_traces` when `< 3` stored traces exist) under both the active baseline rule and a candidate rule, restoring the active policy in a `finally` block without polluting `mesh_traces`, emitting per-trace outcome flips, latency deltas, a recommendation (`SAFE_TO_PROMOTE`, `REVIEW_FLIPS`, `HIGH_IMPACT_BLOCK`), an honest `"what_this_does_not_show"` boundary note, and a canonical `report_sha256` digest ([reports/policy_replay_diff.json](reports/policy_replay_diff.json)).
- **Prometheus Metrics**: Exposes `platform_mesh_policy_revisions_total`, `platform_mesh_replay_diffs_total`, and `platform_mesh_replay_flips_total` on `/metrics`.

## Quickstart

### 1. Local Development (`uv`)

```bash
uv venv
uv pip install -e ".[dev]"

# Start the control plane (uses SQLite by default)
platform-mesh serve --host 127.0.0.1 --port 8080

# Run the live 6-service E2E + chaos failover + flywheel harness
platform-mesh e2e --output reports/mesh_e2e_receipt.json

# Recompute the receipt's unkeyed SHA-256 (not a signature)
platform-mesh verify-receipt reports/mesh_e2e_receipt.json

# Run the 24-probe red-team & groundedness CI release gate (exits 0 on PASS_RELEASE, 1 on BLOCK_RELEASE)
platform-mesh eval-gate --embedded --output reports/release_gate_scorecard.json

# Replay recent/canonical traffic under a candidate policy and write a SHA-256 signed diff report
platform-mesh replay-diff --embedded --firewall-mode strict --output reports/policy_replay_diff.json
```

### 2. Full Production Stack (Docker Compose)

Wires all 6 services + PostgreSQL 16 (with healthcheck and `migrations/001_init.sql`) + Prometheus (`:9090`) + Grafana (`:3000`, pre-provisioned datasource and SLO dashboard):

```bash
docker compose up --build
```

### 3. 1-Command Public Cloud Deployment (Single-Container Embedded Mode: Fly.io · Render · Cloud Run)

Set `PLATFORM_MESH_MODE=embedded` (configured by default in `Dockerfile`, [fly.toml](fly.toml), [render.yaml](render.yaml), and [deploy/cloudrun.yaml](deploy/cloudrun.yaml)) to run all five downstream services in-process via `httpx.ASGITransport` inside a single container with zero external network hops (keep `PLATFORM_MESH_MODE=http` for multi-container `docker-compose.yml`).

Ready-to-deploy manifests are included for three managed container platforms, all wired to port `8000` with `/health` probes:

- **Fly.io** ([fly.toml](fly.toml)):
  ```bash
  fly launch --no-deploy && fly deploy
  ```
- **Render Blueprint** ([render.yaml](render.yaml) — Docker web service + managed PostgreSQL `free` plan):
  Deploy directly from the repository root via Render Blueprints.
- **Google Cloud Run** ([deploy/cloudrun.yaml](deploy/cloudrun.yaml) — Knative `Service` with readiness/liveness probes & secret refs):
  ```bash
  gcloud run services replace deploy/cloudrun.yaml --region us-central1
  ```
- **Post-Deploy Live Smoke Check** ([scripts/smoke_live_url.py](scripts/smoke_live_url.py)):
  ```bash
  python scripts/smoke_live_url.py --base-url https://ai-platform-mesh.fly.dev
  # Optional authenticated pipeline probe:
  python scripts/smoke_live_url.py --base-url https://ai-platform-mesh.fly.dev --api-key mesh-key-alpha-dev
  ```

## HTTP API Reference

| Method & Path | Auth | Description |
|---|---|---|
| `GET /` & `/assets/*` | Public | Compiled zero-CDN Signal Desk Command Studio SPA (with inline HTML fallback) |
| `GET /health` | Public | Control-plane liveness probe |
| `GET /v1/mesh/health` | Public | Live health probe across all 5 downstream services + telemetry snapshot |
| `GET /v1/mesh/overview` | Public | Plain-English overview, 6-service readiness, `"what_this_does_not_show"` boundaries, and Before/After wipe payload |
| `GET /v1/mesh/signoffs/{case_id}` & `POST .../stamp` | `X-API-Key` or `Bearer` JWT | Inspect and stamp the 3 independent human review roles (`security_reviewer`, `clinical_lead`, `compliance_officer`) with Merkle vault sync |
| `POST /v1/auth/token` | API Key in body | Mint an HMAC-SHA256 JWT (`Bearer` token) scoped to a tenant |
| `POST /v1/mesh/execute` | `X-API-Key` or `Bearer` JWT | Execute multi-hop pipeline (`workflow`: `rag`, `clinical`, or `chat`) with W3C `traceparent` and optional BYOK headers (`X-Upstream-Provider`, `X-Upstream-Model`, `X-Upstream-Base-URL`, `X-Upstream-API-Key` — key is never logged or persisted) |
| `POST /v1/mesh/execute/stream` | `X-API-Key` or `Bearer` JWT | Real-time hop-by-hop SSE execution stream (`trace_started`, `hop_*`, `firewall_blocked`, `failover_triggered`, `citation_verified`, `abstention_triggered`, `audit_sealed`, `done`) with optional BYOK headers |
| `POST /v1/mesh/ingest` | `X-API-Key` or `Bearer` JWT | Upload a custom `.txt`/`.md` document (up to 500 KB) into VeriCite RAG / embedded SQLite FTS5 index for immediate live citation |
| `GET /v1/mesh/traces/{trace_id}/receipt` | `X-API-Key` or `Bearer` JWT | Export a self-contained SHA-256 signed proof receipt (`?format=json\|html`, `?download=1`) with hop timings, citations, PHI redaction count, `model_source`, and `"what_this_does_not_show"` boundaries |
| `POST /v1/mesh/chaos/upstream` & `GET /v1/mesh/chaos/state` | `X-API-Key` or `Bearer` JWT | Toggle live primary upstream HTTP 503 fault injection and inspect InferLens failover telemetry |
| `POST /v1/mesh/chaos/burst` | `X-API-Key` or `Bearer` JWT | Run N concurrent mesh requests and report served/dropped counts, failovers, backend split, and p50/p95 latency |
| `GET/POST /v1/mesh/policy` | `X-API-Key` or `Bearer` JWT | Inspect and update live runtime policy thresholds (`rag_top_k`, `abstain_on_low_support`, `firewall_mode`, `clinical_escalate_red_flags`), recording an immutable SHA-256 policy version |
| `GET /v1/mesh/policy/history` & `POST /v1/mesh/policy/rollback` | `X-API-Key` or `Bearer` JWT | List immutable policy versions per tenant and 1-click restore any prior version as a new active revision |
| `POST /v1/mesh/replay/diff`, `/stream` & `GET /v1/mesh/replay/history` | `X-API-Key` or `Bearer` JWT | Run non-destructive baseline-vs-candidate live trace replay diff (JSON or SSE) and inspect tenant-isolated replay history |
| `GET /v1/mesh/hitl/queue` & `POST /v1/mesh/hitl/{case_id}/sign` | `X-API-Key` or `Bearer` JWT | Proxy live clinician HITL review queue and 21 CFR Part 11 electronic sign-off |
| `GET /v1/mesh/hitl/verify` & `POST/GET /v1/mesh/hitl/export` | `X-API-Key` or `Bearer` JWT | Proxy live Merkle vault integrity verification and 21 CFR Part 11 ZIP bundle export/download |
| `POST /v1/mesh/flywheel` & `/v1/mesh/flywheel/stream` | `X-API-Key` or `Bearer` JWT | Closed-loop clinician override collection + DataForge Align hygiene audit & DPO beta sweep (JSON or SSE) |
| `POST /v1/mesh/eval/run` & `/v1/mesh/eval/run/stream` | `X-API-Key` or `Bearer` JWT | Run the 24-probe Red-Team & Groundedness Release Gate synchronously or as live probe-by-probe SSE |
| `GET /v1/mesh/eval/history` & `/v1/mesh/eval/{run_id}/scorecard` | `X-API-Key` or `Bearer` JWT | List tenant-isolated release gate history and fetch or download (`?download=1`) SHA-256 signed scorecards |
| `GET /v1/mesh/finops/summary` | `X-API-Key` or `Bearer` JWT | Tenant-isolated live spend, token usage, unit economics (`cost_per_verified_answer_usd`), and budget utilization |
| `POST /v1/mesh/finops/budget` | `X-API-Key` or `Bearer` JWT | Configure per-tenant `monthly_budget_usd`, `max_tokens_per_day`, and `hard_enforce` (returns HTTP `429` / `TENANT_BUDGET_EXCEEDED` when cap is reached) |
| `GET /v1/mesh/finops/export` | `X-API-Key` or `Bearer` JWT | Export tenant-isolated usage ledger as RFC 4180 CSV or JSON (`?format=csv\|json`, `?download=1`) |
| `GET /v1/mesh/traces` & `/v1/mesh/traces/{trace_id}` | `X-API-Key` or `Bearer` JWT | List tenant-isolated traces or inspect full per-hop span breakdown for a single trace |
| `GET /v1/mesh/metrics/summary` | Optional | Structured JSON summary of live Prometheus counters, hop p50/p95 latencies, policy, and recent traces |
| `GET /metrics` | Public | Prometheus `text/plain; version=0.0.4` scrape endpoint |
| `POST /v1/mesh/governed-answer` | `X-API-Key` or `Bearer` JWT | Hop 1 firewall screen, then Hop 3 and Hop 6 (Semantic Trust Plane) together; `DRIFT_BLOCKED` when their OKF hashes differ |
| `POST /v1/mesh/semantic/query` · `GET /v1/mesh/semantic/verify` · `GET /v1/mesh/semantic/eval` | `X-API-Key` or `Bearer` JWT | Proxy to Hop 6, the Semantic Trust Plane |
| `GET /s2s/` | Public | Static Sense-to-Silicon prototype UI (branch `s2s-ux`) |

## Prometheus SLO Alert Rules

Configured in [deploy/prometheus/alerts.yml](deploy/prometheus/alerts.yml) and visualized in [deploy/grafana/dashboards/platform_mesh_slo.json](deploy/grafana/dashboards/platform_mesh_slo.json):

- `PlatformMeshHighP95Latency`: Fires when any hop p95 latency exceeds `500ms` for 2m.
- `PlatformMesh5xxErrorBurnRate`: Fires when 5xx error ratio exceeds `1%` over 5m.
- `PlatformMeshFirewallInjectionSpike`: Fires when Hop 1 prompt-injection blocks exceed `0.5 req/s`.
- `PlatformMeshAbstentionSpike`: Fires when calibrated abstention ratio exceeds `35%` for 3m.

## Testing & Linting

Full suite: `102` passing tests across auth, multi-tenant storage, chaos failover, 24-probe release gate, policy replay diff, and per-tenant FinOps budget guardrails (`platform_mesh_tokens_total`, `platform_mesh_spend_usd_total`, `platform_mesh_budget_blocks_total`).

```bash
pytest -q
ruff check src tests scripts
```
