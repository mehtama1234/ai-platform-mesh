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
│ Signal-Desk Control Plane UI (/) · SQLite / PostgreSQL Trace Ledger     │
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
| `GET /` | Public | Zero-CDN Signal-Desk Live Platform Mesh Console (5-hop topology, trace waterfall, flywheel trigger) |
| `GET /health` | Public | Control-plane liveness probe |
| `GET /v1/mesh/health` | Public | Live health probe across all 5 downstream services + telemetry snapshot |
| `POST /v1/auth/token` | API Key in body | Mint an HMAC-SHA256 JWT (`Bearer` token) scoped to a tenant |
| `POST /v1/mesh/execute` | `X-API-Key` or `Bearer` JWT | Execute multi-hop pipeline (`workflow`: `rag`, `clinical`, or `chat`) with W3C `traceparent` |
| `POST /v1/mesh/flywheel` | `X-API-Key` or `Bearer` JWT | Collect clinician overrides from Hop 4 and run DataForge Align hygiene audit + CPU DPO smoke sweep |
| `GET /v1/mesh/traces` | `X-API-Key` or `Bearer` JWT | List tenant-isolated traces, per-hop spans, and flywheel runs |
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
