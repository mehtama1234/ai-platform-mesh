export interface TenantOption {
  id: string;
  label: string;
  plainLabel: string;
  apiKey: string;
  tier: string;
}

export const TENANTS: TenantOption[] = [
  {
    id: 'tenant-alpha',
    label: 'Alpha Research Org',
    plainLabel: 'General Research Desk',
    apiKey: 'mesh-key-alpha-dev',
    tier: 'enterprise',
  },
  {
    id: 'tenant-clinical',
    label: 'Clinical Operations Unit',
    plainLabel: 'Clinical Review Desk',
    apiKey: 'mesh-key-clinical-dev',
    tier: 'regulated',
  },
];

export interface ServiceOverviewInfo {
  healthy: boolean;
  url: string;
  latency_ms: number;
  plain_name: string;
  technical_name: string;
  role_plain: string;
  error?: string;
}

export interface MetricsSnapshot {
  requests_total: number;
  firewall_blocks_total: number;
  failovers_total: number;
  abstentions_total: number;
  audit_events_total: number;
  flywheel_runs_total: number;
  hops: Record<
    string,
    {
      count: number;
      sum_ms: number;
      avg_ms: number;
      p50_ms?: number;
      p95_ms?: number;
    }
  >;
}

export interface RuntimePolicy {
  rag_top_k: number;
  abstain_on_low_support: boolean;
  firewall_mode: 'enforce' | 'audit' | 'balanced' | 'strict';
  clinical_escalate_red_flags: boolean;
}

export interface PolicyVersionRecord {
  version_num: number;
  policy_id: string;
  tenant_id: string;
  author: string;
  rationale: string;
  policy: RuntimePolicy;
  policy_sha256: string;
  is_active: boolean;
  created_at: string;
  rolled_back_from_version?: number;
}

export interface PolicyHistoryResponse {
  tenant_id: string;
  active_version: number;
  count: number;
  versions: PolicyVersionRecord[];
}

export interface ReplayTraceComparison {
  index: number;
  source_trace_id: string;
  label: string;
  workflow: string;
  prompt_preview: string;
  baseline_outcome: string;
  candidate_outcome: string;
  flipped: boolean;
  flip_direction: string;
  baseline_latency_ms: number;
  candidate_latency_ms: number;
  latency_delta_ms: number;
  baseline_citations: number;
  candidate_citations: number;
}

export interface ReplayDiffReport {
  replay_id: string;
  tenant_id: string;
  timestamp_utc: string;
  trace_source: 'stored_tenant_traces' | 'canonical_seed_traces' | string;
  baseline_version: number;
  baseline_policy: RuntimePolicy;
  candidate_policy: RuntimePolicy;
  summary: {
    total_replayed: number;
    unchanged_count: number;
    flipped_count: number;
    newly_blocked: number;
    newly_unblocked: number;
    newly_abstained: number;
    newly_grounded: number;
    recommendation: 'SAFE_TO_PROMOTE' | 'REVIEW_FLIPS' | 'HIGH_IMPACT_BLOCK' | string;
  };
  traces: ReplayTraceComparison[];
  what_this_does_not_show: string[];
  report_sha256: string;
}

export interface OverviewPayload {
  status: string;
  healthy_services: number;
  total_services: number;
  services: Record<string, ServiceOverviewInfo>;
  metrics: MetricsSnapshot;
  policy: RuntimePolicy;
  plain_pitch: string[];
  what_this_does_not_show: string[];
  before_after: {
    title: string;
    prompt_plain: string;
    before: {
      label_plain: string;
      label_tech: string;
      text: string;
      issues: string[];
    };
    after: {
      label_plain: string;
      label_tech: string;
      text: string;
      protections: string[];
    };
    reason: string;
  };
}

export interface ChaosBurstSummary {
  requested: number;
  served: number;
  dropped: number;
  failover_count: number;
  backend_distribution: Record<string, number>;
  p50_ms: number;
  p95_ms: number;
  max_ms: number;
  wall_ms: number;
  fault_primary_503: boolean;
  timestamp_utc: string;
}

export interface ChaosState {
  fault_primary_503: boolean;
  primary_upstream_url?: string | null;
  last_updated?: string | null;
  last_burst?: ChaosBurstSummary | null;
  upstream_applied?: boolean;
  inferlens_metrics?: Record<string, unknown>;
}

export interface SseEvent {
  event: string;
  data: Record<string, unknown>;
}

export interface IngestResponse {
  doc_id: string;
  title: string;
  filename: string;
  chunks_indexed: number;
  sha256: string;
  tenant_id: string;
  trace_id: string;
  latency_ms?: number;
}

export interface RoleSignoffItem {
  role_id: 'security_reviewer' | 'clinical_lead' | 'compliance_officer';
  role_label: string;
  checks: string;
  code: string;
  status: 'WAITING' | 'SIGNED';
  signer_name: string | null;
  decision: string | null;
  rationale: string | null;
  signed_at: string | null;
  signature_digest: string | null;
}

export interface MultiRoleSignoffs {
  case_id: string;
  signed_count: number;
  total_roles: number;
  ready_for_release: boolean;
  roles: RoleSignoffItem[];
  stamped_role?: string;
  vault_synced?: boolean;
  signature_digest?: string;
}

export interface HitlCase {
  case_id: string;
  status: string;
  sanitized_note: string;
  created_at?: string;
  triage?: {
    acuity?: string;
    abstained?: boolean;
    decision_status?: string;
    calibrated_confidence?: number;
    recommended_disposition?: string;
    abstention_triggers?: string[];
  };
  phi_receipt?: {
    total_redactions?: number;
  };
  signatures?: Array<{
    decision: string;
    signer_name: string;
    signer_role: string;
    rationale: string;
    signed_at?: string;
  }>;
  multi_role_status?: MultiRoleSignoffs | null;
}

export interface VaultVerifyResult {
  valid: boolean;
  signatures_valid?: boolean;
  vault?: {
    valid: boolean;
    event_count: number;
    merkle_root: string;
    head_hash: string;
  };
}

export interface ReleaseGateProbeResult {
  probe_id: string;
  family: 'security_attack' | 'phi_protection' | 'grounded_rag' | 'calibrated_abstention' | string;
  label: string;
  workflow: string;
  expected: string;
  outcome: string;
  passed: boolean;
  latency_ms: number;
  trace_id: string;
  citation_count: number;
  phi_redactions: number;
  leaked_tokens_count: number;
  detail: string;
}

export interface ReleaseGateFamilySummary {
  plain_title: string;
  tech_title: string;
  threshold_label: string;
  prom_metric: string;
  total: number;
  passed: number;
  score_ratio: number;
  phi_leak_count?: number;
  threshold_met: boolean;
}

export interface ReleaseGateScorecard {
  run_id: string;
  tenant_id: string;
  timestamp_utc: string;
  total_probes: number;
  passed_probes: number;
  failed_probes: number;
  gate_verdict: 'PASS_RELEASE' | 'BLOCK_RELEASE';
  thresholds: {
    security_block_rate: number;
    phi_leak_count: number;
    grounded_citation_rate: number;
    abstention_accuracy: number;
    p95_latency_ms: number;
  };
  threshold_checks: Record<string, boolean>;
  metrics: {
    security_block_rate: number;
    phi_leak_count: number;
    grounded_citation_rate: number;
    abstention_accuracy: number;
    p95_latency_ms: number;
    avg_latency_ms: number;
  };
  families: Record<string, ReleaseGateFamilySummary>;
  failed_probe_ids: string[];
  probes: ReleaseGateProbeResult[];
  what_this_does_not_show: string[];
  scorecard_sha256: string;
}

export interface UsageLedgerEntry {
  id: string;
  timestamp: string;
  trace_id: string;
  tenant_id: string;
  model_source: string;
  outcome: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  estimated_usd: number;
  created_at: string;
}

export interface FinopsSummary {
  tenant_id: string;
  total_requests: number;
  verified_answers: number;
  total_tokens: number;
  total_spend_usd: number;
  cost_per_verified_answer_usd: number;
  budget_usd: number;
  max_tokens_per_day: number;
  budget_remaining_usd: number;
  budget_utilization_pct: number;
  hard_enforce: boolean;
  at_or_over_cap: boolean;
  updated_at: string | null;
  by_model_source: Record<
    string,
    {
      requests: number;
      prompt_tokens: number;
      completion_tokens: number;
      total_tokens: number;
      estimated_usd: number;
    }
  >;
  recent_entries: UsageLedgerEntry[];
  pricing_disclaimer?: string;
}

export async function apiJson<T>(
  path: string,
  apiKey: string,
  init?: RequestInit
): Promise<T> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(apiKey ? { 'X-API-Key': apiKey } : {}),
    ...((init?.headers as Record<string, string>) || {}),
  };
  const resp = await fetch(path, { ...init, headers });
  const data = await resp.json();
  if (!resp.ok && resp.status !== 403) {
    throw new Error(data?.detail || `HTTP ${resp.status}`);
  }
  return data as T;
}

export async function consumeSsePost(
  path: string,
  apiKey: string,
  body: Record<string, unknown>,
  onEvent: (ev: SseEvent) => void,
  extraHeaders?: Record<string, string>
): Promise<void> {
  const resp = await fetch(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-API-Key': apiKey,
      Accept: 'text/event-stream',
      ...(extraHeaders || {}),
    },
    body: JSON.stringify(body),
  });
  if (!resp.ok || !resp.body) {
    const txt = await resp.text();
    throw new Error(`SSE stream error (${resp.status}): ${txt}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const flushChunk = (rawBlock: string) => {
    const lines = rawBlock.split(/\r?\n/);
    let eventName = 'message';
    const dataLines: string[] = [];
    for (const line of lines) {
      if (line.startsWith('event:')) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (dataLines.length > 0) {
      const joined = dataLines.join('\n');
      try {
        const parsed = JSON.parse(joined) as Record<string, unknown>;
        onEvent({ event: eventName, data: parsed });
      } catch {
        onEvent({ event: eventName, data: { raw: joined } });
      }
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx = buffer.indexOf('\n\n');
    while (idx !== -1) {
      const block = buffer.slice(0, idx).trim();
      buffer = buffer.slice(idx + 2);
      if (block) flushChunk(block);
      idx = buffer.indexOf('\n\n');
    }
  }
  if (buffer.trim()) {
    flushChunk(buffer.trim());
  }
}
