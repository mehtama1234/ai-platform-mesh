# AI Platform Mesh

Multi-tenant 5-hop AI control plane that connects five independent FastAPI services—**TrustPlane Firewall**, **InferLens Bench**, **VeriCite RAG**, **Clinical Audit Workbench**, and **DataForge Align**—into a single observable production pipeline with W3C `traceparent` propagation, HMAC-SHA256 JWT + API-key tenant isolation, Prometheus SLO instrumentation, Grafana dashboards, PostgreSQL/SQLite persistence, and a closed-loop clinician-override alignment flywheel.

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

Verified locally via `scripts/chaos_load_test.py` (`mode: local_live_6service_mesh`), booting all 5 real sibling FastAPI apps, 2 OpenAI-compatible inference upstreams (primary + secondary), and `ai-platform-mesh` on real localhost TCP ports. Signed receipt stored in [reports/mesh_e2e_receipt.json](reports/mesh_e2e_receipt.json).

| Verification Gate | Measured Result |
|---|---|
| Live Services Verified | `6 / 6` (`ai-platform-mesh`, `trustplane-firewall`, `inferlens-bench`, `vericite-rag`, `clinical-audit-workbench`, `dataforge-align`) |
| Concurrent Grounded RAG Load | `8 / 8` grounded with verified span citations + W3C `traceparent` |
| Clinical HITL + HIPAA PHI Redaction | `3` cases queued, `0` raw PHI leaks, Merkle vault `valid=true` (`222fa1a14c780c67...`) |
| OWASP Prompt-Injection Security | `4 / 4` blocked at Hop 1 (`HTTP 403`), `0` downstream hop calls |
| Unanswerable Query Abstention | `2 / 2` calibrated abstentions at Hop 3 (`vericite-rag`) |
| Live Chaos Failover (Primary HTTP 503) | `10 / 10` requests served by `sglang-balanced-secondary`, **`0` dropped requests**, `2` InferLens failovers recorded |
| Closed-Loop Flywheel (Hop 4 → Hop 5) | Clinician override `case-b08aa88eebde` → DataForge DPO smoke (`7/7` clean records, `cleaned_win_rate=1.0`, `best_beta=0.25`, `KL=0.1133`, ledger `exp_0001`) |
| Prometheus `/metrics` Scrape | `7 / 7` metric families populated (`requests_total`, `hop_latency_seconds`, `firewall_blocks_total`, `failovers_total`, `abstentions_total`, `audit_events_total`, `flywheel_runs_total`) |
| Multi-Tenant Trace Isolation | `tenant-alpha`: 24 traces, `tenant-clinical`: 3 traces (strictly isolated) |
| Receipt SHA-256 | `efbbc7343bac263e4b44f0f2c71c879ec30bb7194373dd2462239f6378a945e8` |

## Live Streaming Signal Desk Command Studio (`web/` -> `static/`)

Compiled zero-CDN React 18 + TypeScript + Vite SPA served directly by FastAPI at `/` and `/assets/*` (with clean fallback to the inline console if `static/index.html` is absent). Features warm alabaster (`research-light`) and deep slate (`research-dark`) themes, live 6-service health strip, tenant switcher (`tenant-alpha` / `tenant-clinical`), and 4 interactive workspaces:

1. **Live Execution (`#execute`)**: Real-time 5-hop SSE pipeline (`POST /v1/mesh/execute/stream`) with preset scenarios (*Grounded RAG*, *Clinical Note with PHI*, *OWASP Prompt Injection*, *Unanswerable Query*), live latency bars, W3C `traceparent`, verified citation cards, PHI redaction pills, and firewall block / abstention callouts.
2. **Chaos & Failover (`#chaos`)**: Live primary upstream HTTP 503 fault toggle (`POST /v1/mesh/chaos/upstream`), 10-request concurrent burst runner (`POST /v1/mesh/chaos/burst`), runtime policy threshold controls (`POST /v1/mesh/policy`), and Prometheus per-hop p50/p95 latency telemetry.
3. **Clinician HITL & Audit Vault (`#hitl`)**: Split-pane clinician review queue (`GET /v1/mesh/hitl/queue`), 21 CFR Part 11 electronic sign-off (`POST /v1/mesh/hitl/{case_id}/sign`), live Merkle Vault verification badge (`GET /v1/mesh/hitl/verify`), and 1-click inspection ZIP export (`POST /v1/mesh/hitl/export`).
4. **DPO Flywheel & Traces (`#flywheel`)**: Real-time SSE closed-loop alignment flywheel (`POST /v1/mesh/flywheel/stream`) with before/after holdout win-rate bars, best beta, KL divergence, hash-chained ablation ledger entry, and click-to-inspect tenant trace waterfalls (`GET /v1/mesh/traces/{trace_id}`).

### Verified Full-Stack Playwright E2E Matrix (`reports/mesh_ui_e2e_receipt.json`)

Verified via `scripts/verify_mesh_ui.py` against all 6 live services in headless Chromium:

| Studio Verification Gate | Measured Result |
|---|---|
| Static Bundle Integrity | `3` compiled assets scanned, `0` external CDN URLs, `0` banned clichés |
| Layout & Theme Matrix (`1280×800` & `390×844` × Light & Dark × 4 Views) | `16 / 16` passed, `0` horizontal overflows, `0` console/page errors, `0` external requests |
| WCAG AA Contrast Ratio | Light: body `15.52:1`, heading `16.91:1`, muted `7.43:1` · Dark: body `16.86:1`, heading `15.58:1`, muted `7.91:1` |
| Interactive Live E2E Flows | Grounded RAG SSE (`GROUNDED` + W3C `traceparent`), OWASP Injection (`BLOCKED_BY_FIREWALL`), Chaos 503 Burst (`10/10` served, `0` dropped, `10` failovers), Clinician HITL Sign-Off (`MERKLE VAULT: VALID`), DPO Flywheel SSE (`100%` cleaned win-rate + ledger hash) |
| Signed Receipt SHA-256 | `65f38f8e3a722e4b9a7974733f721c58384eb439e5b1a1d68d2185ff52441709` |

## Quickstart

### 1. Local Development (`uv`)

```bash
uv venv
uv pip install -e ".[dev]"

# Start the control plane (uses SQLite by default)
platform-mesh serve --host 127.0.0.1 --port 8080

# Run the live 6-service E2E + chaos failover + flywheel harness
platform-mesh e2e --output reports/mesh_e2e_receipt.json

# Verify the SHA-256 signed receipt
platform-mesh verify-receipt reports/mesh_e2e_receipt.json
```

### 2. Full Production Stack (Docker Compose)

Wires all 6 services + PostgreSQL 16 (with healthcheck and `migrations/001_init.sql`) + Prometheus (`:9090`) + Grafana (`:3000`, pre-provisioned datasource and SLO dashboard):

```bash
docker compose up --build
```

## HTTP API Reference

| Method & Path | Auth | Description |
|---|---|---|
| `GET /` & `/assets/*` | Public | Compiled zero-CDN Signal Desk Command Studio SPA (with inline HTML fallback) |
| `GET /health` | Public | Control-plane liveness probe |
| `GET /v1/mesh/health` | Public | Live health probe across all 5 downstream services + telemetry snapshot |
| `POST /v1/auth/token` | API Key in body | Mint an HMAC-SHA256 JWT (`Bearer` token) scoped to a tenant |
| `POST /v1/mesh/execute` | `X-API-Key` or `Bearer` JWT | Execute multi-hop pipeline (`workflow`: `rag`, `clinical`, or `chat`) with W3C `traceparent` |
| `POST /v1/mesh/execute/stream` | `X-API-Key` or `Bearer` JWT | Real-time hop-by-hop SSE execution stream (`trace_started`, `hop_*`, `firewall_blocked`, `failover_triggered`, `citation_verified`, `abstention_triggered`, `audit_sealed`, `done`) |
| `POST /v1/mesh/chaos/upstream` & `GET /v1/mesh/chaos/state` | `X-API-Key` or `Bearer` JWT | Toggle live primary upstream HTTP 503 fault injection and inspect InferLens failover telemetry |
| `POST /v1/mesh/chaos/burst` | `X-API-Key` or `Bearer` JWT | Run N concurrent mesh requests and report served/dropped counts, failovers, backend split, and p50/p95 latency |
| `GET/POST /v1/mesh/policy` | `X-API-Key` or `Bearer` JWT | Inspect and update live runtime policy thresholds (`rag_top_k`, `abstain_on_low_support`, `firewall_mode`, `clinical_escalate_red_flags`) |
| `GET /v1/mesh/hitl/queue` & `POST /v1/mesh/hitl/{case_id}/sign` | `X-API-Key` or `Bearer` JWT | Proxy live clinician HITL review queue and 21 CFR Part 11 electronic sign-off |
| `GET /v1/mesh/hitl/verify` & `POST/GET /v1/mesh/hitl/export` | `X-API-Key` or `Bearer` JWT | Proxy live Merkle vault integrity verification and 21 CFR Part 11 ZIP bundle export/download |
| `POST /v1/mesh/flywheel` & `/v1/mesh/flywheel/stream` | `X-API-Key` or `Bearer` JWT | Closed-loop clinician override collection + DataForge Align hygiene audit & DPO beta sweep (JSON or SSE) |
| `GET /v1/mesh/traces` & `/v1/mesh/traces/{trace_id}` | `X-API-Key` or `Bearer` JWT | List tenant-isolated traces or inspect full per-hop span breakdown for a single trace |
| `GET /v1/mesh/metrics/summary` | Optional | Structured JSON summary of live Prometheus counters, hop p50/p95 latencies, policy, and recent traces |
| `GET /metrics` | Public | Prometheus `text/plain; version=0.0.4` scrape endpoint |

## Prometheus SLO Alert Rules

Configured in [deploy/prometheus/alerts.yml](deploy/prometheus/alerts.yml) and visualized in [deploy/grafana/dashboards/platform_mesh_slo.json](deploy/grafana/dashboards/platform_mesh_slo.json):

- `PlatformMeshHighP95Latency`: Fires when any hop p95 latency exceeds `500ms` for 2m.
- `PlatformMesh5xxErrorBurnRate`: Fires when 5xx error ratio exceeds `1%` over 5m.
- `PlatformMeshFirewallInjectionSpike`: Fires when Hop 1 prompt-injection blocks exceed `0.5 req/s`.
- `PlatformMeshAbstentionSpike`: Fires when calibrated abstention ratio exceeds `35%` for 3m.

## Testing & Linting

```bash
pytest -q
ruff check src tests
```
