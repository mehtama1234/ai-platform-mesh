import React, { useEffect, useState } from 'react';
import {
  apiJson,
  ChaosBurstSummary,
  ChaosState,
  MetricsSnapshot,
  RuntimePolicy,
} from '../api';

interface StressTestStepProps {
  apiKey: string;
  techMode: boolean;
  metrics: MetricsSnapshot | null;
  onRefreshOverview: () => void;
}

interface ProvenanceSpec {
  id: string;
  title: string;
  value: string;
  promMetric: string;
  whatWasTested: string;
  doubleCheck: string;
  whatDoesNotShow: string;
}

export const StressTestStep: React.FC<StressTestStepProps> = ({
  apiKey,
  techMode,
  metrics,
  onRefreshOverview,
}) => {
  const [chaos, setChaos] = useState<ChaosState | null>(null);
  const [policy, setPolicy] = useState<RuntimePolicy | null>(null);
  const [burst, setBurst] = useState<ChaosBurstSummary | null>(null);
  const [busyFault, setBusyFault] = useState(false);
  const [busyBurst, setBusyBurst] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeProvenance, setActiveProvenance] = useState<ProvenanceSpec | null>(null);

  const loadState = async () => {
    try {
      const [c, p] = await Promise.all([
        apiJson<ChaosState>('/v1/mesh/chaos/state', apiKey),
        apiJson<RuntimePolicy>('/v1/mesh/policy', apiKey),
      ]);
      setChaos(c);
      setPolicy(p);
      if (c.last_burst) setBurst(c.last_burst);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  useEffect(() => {
    loadState();
  }, [apiKey]);

  const toggleFault = async () => {
    setBusyFault(true);
    setError(null);
    try {
      const next = !(chaos?.fault_primary_503 ?? false);
      const res = await apiJson<ChaosState>('/v1/mesh/chaos/upstream', apiKey, {
        method: 'POST',
        body: JSON.stringify({ fault_primary_503: next }),
      });
      setChaos((prev) => ({ ...prev, ...res }));
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyFault(false);
    }
  };

  const updateTopK = async (nextTopK: number) => {
    setPolicy((prev) => (prev ? { ...prev, rag_top_k: nextTopK } : prev));
    try {
      const res = await apiJson<RuntimePolicy>('/v1/mesh/policy', apiKey, {
        method: 'POST',
        body: JSON.stringify({ rag_top_k: nextTopK }),
      });
      setPolicy(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const runBurst = async () => {
    setBusyBurst(true);
    setError(null);
    try {
      const res = await apiJson<ChaosBurstSummary>('/v1/mesh/chaos/burst', apiKey, {
        method: 'POST',
        body: JSON.stringify({ count: 10, workflow: 'chat' }),
      });
      setBurst(res);
      await loadState();
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyBurst(false);
    }
  };

  const faultOn = Boolean(chaos?.fault_primary_503);
  const topK = policy?.rag_top_k ?? 5;

  const provenanceItems: ProvenanceSpec[] = [
    {
      id: 'served',
      title: techMode ? 'Burst Requests Served (HTTP 200)' : 'Answered during the rush',
      value: burst ? `${burst.served} of ${burst.requested}` : 'Not yet run',
      promMetric: 'ai_platform_mesh_requests_total{status_code="200"}',
      whatWasTested:
        'Sent 10 simultaneous live questions through the Safety Door and Traffic Router while monitoring every HTTP status code.',
      doubleCheck:
        'Each response carries a unique W3C trace ID persisted in the trace ledger and matched against the total count of 200 OK completions.',
      whatDoesNotShow:
        'Does not test multi-region internet latency or sustained multi-hour traffic spikes beyond the local 10-person burst.',
    },
    {
      id: 'dropped',
      title: techMode ? 'Dropped Requests (5xx)' : 'Dropped during outage',
      value: burst ? `${burst.dropped}` : 'Not yet run',
      promMetric: 'ai_platform_mesh_requests_total{status_code="503"}',
      whatWasTested:
        'Counted any caller that received an error or timeout during the 10-person rush.',
      doubleCheck:
        'Computed directly as requested minus HTTP 200 responses from the live async gather array.',
      whatDoesNotShow:
        'If both the main server and the backup server were turned off simultaneously, requests would fail.',
    },
    {
      id: 'failovers',
      title: techMode ? 'Automatic Circuit-Breaker Failovers' : 'Automatic backup switches',
      value: burst ? `${burst.failover_count}` : 'Not yet run',
      promMetric: 'ai_platform_mesh_failovers_total',
      whatWasTested:
        'Verified that when the main answer server returns 503 Unavailable, the Traffic Router trips its breaker and routes to the healthy backup server.',
      doubleCheck:
        'Confirmed via X-InferLens-Backend response headers showing traffic landing on the secondary backup server.',
      whatDoesNotShow:
        'Does not test cold-start GPU weight loading times on a brand-new cloud instance.',
    },
    {
      id: 'p95',
      title: techMode ? 'p95 End-to-End Latency' : '95th-percentile speed',
      value: burst ? `${burst.p95_ms.toFixed(1)} ms` : 'Not yet run',
      promMetric: 'ai_platform_mesh_hop_latency_seconds_bucket',
      whatWasTested:
        'Measured wall-clock round-trip time across all 10 concurrent requests and took the 95th percentile.',
      doubleCheck:
        'Sorted individual trace latencies from high-resolution perf_counter timers on the coordinator.',
      whatDoesNotShow:
        'Measures local fast-inference mock/router overhead, not large 70B-parameter token generation time.',
    },
    {
      id: 'blocked',
      title: techMode ? 'Firewall Policy Blocks' : 'Prompt tricks blocked',
      value: `${metrics?.firewall_blocks_total ?? 0}`,
      promMetric: 'ai_platform_mesh_firewall_blocks_total',
      whatWasTested:
        'Live counter of prompt-trickery and policy violations stopped at Station 1 (Safety Door) before reaching downstream servers.',
      doubleCheck:
        'Incremented only when TrustPlane returns HTTP 403 / decision=block and recorded in the trace store.',
      whatDoesNotShow:
        'No automated filter catches 100% of novel adversarial phrasing; high-stakes tasks still require human sign-off in Step 4.',
    },
  ];

  return (
    <section aria-labelledby="step3-heading">
      <div className="plate__head" style={{ marginBottom: 10 }}>
        <div>
          <p className="hero-kicker">
            {techMode ? 'CHAOS FAULT INJECTION · POLICY ENGINE · PROMETHEUS SLOS' : 'PROVE IT HOLDS UP UNDER ATTACK & OUTAGE'}
          </p>
          <h1 id="step3-heading" className="hero-title" style={{ marginBottom: 4 }}>
            {techMode ? (
              <>
                Live primary-503 fault injection &amp; <em>failover SLO verification</em>
              </>
            ) : (
              <>
                Turn off the main server and <em>watch the backup take over</em>
              </>
            )}
          </h1>
        </div>
      </div>

      <div className="stress-grid">
        {/* Physical Levers */}
        <div className="plate">
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                {techMode ? 'Live Fault & Policy Levers' : 'Physical Test Levers'}
              </h2>
              <p className="plate__sub">
                {techMode
                  ? 'POST /v1/mesh/chaos/upstream + POST /v1/mesh/policy + POST /v1/mesh/chaos/burst'
                  : 'Flip a switch below to test a real outage, then send a 10-person rush.'}
              </p>
            </div>
          </div>

          <div className="lever-row">
            <div>
              <strong style={{ display: 'block', fontSize: 16 }}>
                {techMode ? 'Primary Upstream HTTP 503 Fault' : 'Turn off the main answer server'}
              </strong>
              <span style={{ color: 'var(--muted)', fontSize: 14 }}>
                {faultOn
                  ? 'Main server is offline (returning 503). Backup server is carrying traffic.'
                  : 'Main server is running normally. Click to simulate a sudden outage.'}
              </span>
            </div>
            <button
              type="button"
              className={`btn-ink ${faultOn ? 'is-conflict' : ''}`}
              data-testid="chaos-fault-toggle"
              aria-pressed={faultOn}
              disabled={busyFault}
              onClick={toggleFault}
            >
              {faultOn
                ? techMode
                  ? 'FAULT ON (503)'
                  : 'Main server OFF · Restore'
                : techMode
                ? 'FAULT OFF'
                : 'Turn off main server'}
            </button>
          </div>

          <div className="lever-row" style={{ flexDirection: 'column', alignItems: 'stretch' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
              <label htmlFor="topk-slider" style={{ fontWeight: 600 }}>
                {techMode ? 'VeriCite Retrieval Top-K Passages' : 'Minimum source passages to check'}
              </label>
              <span className="status-chip state-verified" data-testid="policy-topk-value">
                {topK} {topK === 1 ? 'passage' : 'passages'}
              </span>
            </div>
            <input
              id="topk-slider"
              type="range"
              min={1}
              max={10}
              value={topK}
              className="lever-slider"
              data-testid="policy-topk-slider"
              onChange={(e) => updateTopK(Number(e.target.value))}
            />
          </div>

          <div className="hero-actions" style={{ marginTop: 14 }}>
            <button
              type="button"
              className="btn-rust"
              data-testid="chaos-burst-btn"
              disabled={busyBurst}
              onClick={runBurst}
            >
              {busyBurst
                ? 'Running 10-person rush…'
                : techMode
                ? 'Run 10-Request Chaos Burst'
                : 'Run 10-person rush test'}
            </button>
          </div>

          {error && (
            <div className="plate state-conflict" style={{ marginTop: 12 }}>
              {error}
            </div>
          )}
        </div>

        {/* Click-Any-Number Results Plate */}
        <div className="plate" data-testid={burst ? 'chaos-burst-results' : 'chaos-results-idle'}>
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                {techMode ? 'Measured Burst Telemetry' : 'Click any number to see how it was checked'}
              </h2>
              <p className="plate__sub">
                {burst
                  ? 'Every tile below opens a provenance drawer with what was tested and what it does not show.'
                  : 'Hatched tiles have not been run yet. Run the 10-person rush test to populate live measurements.'}
              </p>
            </div>
          </div>

          <div className="metric-grid">
            {provenanceItems.map((item) => {
              const isUnrun = item.value === 'Not yet run';
              const isConflict = item.id === 'dropped' && burst && burst.dropped > 0;
              const testIdMap: Record<string, string> = {
                served: 'burst-served',
                dropped: 'burst-dropped',
                failovers: 'burst-failovers',
                p95: 'burst-p95',
                blocked: 'metric-blocked',
              };
              return (
                <button
                  key={item.id}
                  type="button"
                  className={`metric-btn ${
                    isConflict
                      ? 'state-conflict'
                      : isUnrun
                      ? 'state-unrun'
                      : 'state-verified'
                  }`}
                  data-testid={`provenance-tile-${item.id}`}
                  onClick={() => setActiveProvenance(item)}
                >
                  <span className="metric-btn__label">{item.title}</span>
                  <span className="metric-btn__value" data-testid={testIdMap[item.id]}>
                    {item.value}
                  </span>
                  <span className="metric-btn__hint">How we checked this →</span>
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* Law 5 Click-Any-Number Provenance Side Drawer */}
      {activeProvenance && (
        <div
          className="drawer-scrim"
          role="dialog"
          aria-modal="true"
          aria-label="Measurement provenance"
          data-testid="provenance-drawer"
          onClick={() => setActiveProvenance(null)}
        >
          <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
            <div className="plate__head" style={{ marginBottom: 0 }}>
              <div>
                <p className="hero-kicker" style={{ marginBottom: 4 }}>
                  PROVENANCE RECORD
                </p>
                <h3 className="plate__title">{activeProvenance.title}</h3>
              </div>
              <button
                type="button"
                className="btn-ink"
                data-testid="close-provenance-btn"
                onClick={() => setActiveProvenance(null)}
              >
                Close
              </button>
            </div>

            <div className="status-chip state-verified" style={{ alignSelf: 'flex-start' }}>
              Measured value: {activeProvenance.value}
            </div>

            <div className="drawer-section">
              <h4>1. What was tested</h4>
              <p>{activeProvenance.whatWasTested}</p>
            </div>

            <div className="drawer-section">
              <h4>2. Independent double-check</h4>
              <p>{activeProvenance.doubleCheck}</p>
            </div>

            <div className="drawer-section">
              <h4>3. What this does not show</h4>
              <p>{activeProvenance.whatDoesNotShow}</p>
            </div>

            {techMode && (
              <div className="drawer-section">
                <h4>Prometheus Counter / Histogram</h4>
                <pre className="mono-box">{activeProvenance.promMetric}</pre>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
};
