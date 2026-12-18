-- AI Platform Mesh multi-tenant trace & closed-loop flywheel schema.
-- Compatible with both SQLite 3.35+ and PostgreSQL 16+.

CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'standard',
    rate_limit_rpm INTEGER NOT NULL DEFAULT 120,
    api_key_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_traces (
    trace_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    workflow TEXT NOT NULL,
    outcome TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    total_latency_ms REAL NOT NULL,
    firewall_decision TEXT,
    inferlens_backend TEXT,
    failover_triggered INTEGER NOT NULL DEFAULT 0,
    rag_abstained INTEGER NOT NULL DEFAULT 0,
    citation_count INTEGER NOT NULL DEFAULT 0,
    clinical_case_id TEXT,
    phi_redactions INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mesh_traces_tenant_created
    ON mesh_traces (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS hop_spans (
    span_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    parent_span_id TEXT,
    tenant_id TEXT NOT NULL,
    hop_name TEXT NOT NULL,
    service_url TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    started_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hop_spans_trace
    ON hop_spans (trace_id);

CREATE TABLE IF NOT EXISTS flywheel_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    source_cases_count INTEGER NOT NULL,
    train_records_count INTEGER NOT NULL,
    cleaned_records_count INTEGER NOT NULL,
    duplicate_rate REAL NOT NULL,
    leakage_rate REAL NOT NULL,
    uncleaned_win_rate REAL NOT NULL,
    cleaned_win_rate REAL NOT NULL,
    win_rate_delta REAL NOT NULL,
    best_beta REAL NOT NULL,
    kl_divergence REAL NOT NULL,
    ledger_entry_id TEXT,
    ledger_entry_hash TEXT,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_flywheel_runs_tenant_created
    ON flywheel_runs (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS role_signoffs (
    case_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    role_label TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SIGNED',
    signer_name TEXT NOT NULL,
    decision TEXT NOT NULL,
    rationale TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    signature_digest TEXT NOT NULL,
    PRIMARY KEY (case_id, role_id)
);

CREATE INDEX IF NOT EXISTS idx_role_signoffs_case
    ON role_signoffs (case_id);

CREATE TABLE IF NOT EXISTS eval_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    gate_verdict TEXT NOT NULL,
    total_probes INTEGER NOT NULL,
    passed_probes INTEGER NOT NULL,
    failed_probes INTEGER NOT NULL,
    security_block_rate REAL NOT NULL,
    phi_leak_count INTEGER NOT NULL,
    grounded_citation_rate REAL NOT NULL,
    abstention_accuracy REAL NOT NULL,
    p95_latency_ms REAL NOT NULL,
    scorecard_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    scorecard_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_tenant_created
    ON eval_runs (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS policy_versions (
    version_num INTEGER NOT NULL,
    policy_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    author TEXT NOT NULL,
    rationale TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    policy_sha256 TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, version_num)
);

CREATE INDEX IF NOT EXISTS idx_policy_versions_tenant_active
    ON policy_versions (tenant_id, is_active, version_num);

CREATE TABLE IF NOT EXISTS replay_runs (
    replay_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    baseline_version INTEGER NOT NULL,
    candidate_policy_json TEXT NOT NULL,
    report_json TEXT NOT NULL,
    report_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_replay_runs_tenant_created
    ON replay_runs (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS tenant_budgets (
    tenant_id TEXT PRIMARY KEY,
    monthly_budget_usd REAL NOT NULL DEFAULT 25.0,
    max_tokens_per_day INTEGER NOT NULL DEFAULT 0,
    hard_enforce INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    model_source TEXT NOT NULL,
    outcome TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    estimated_usd REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_ledger_tenant_created
    ON usage_ledger (tenant_id, created_at);
