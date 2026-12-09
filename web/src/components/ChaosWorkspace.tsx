import React, { useEffect, useState } from 'react';
import {
  apiJson,
  ChaosBurstSummary,
  ChaosState,
  MetricsSnapshot,
  RuntimePolicy,
} from '../api';

interface Props {
  apiKey: string;
  onUpdated: () => void;
}

export const ChaosWorkspace: React.FC<Props> = ({ apiKey, onUpdated }) => {
  const [chaos, setChaos] = useState<ChaosState>({ fault_primary_503: false });
  const [policy, setPolicy] = useState<RuntimePolicy>({
    rag_top_k: 5,
    abstain_on_low_support: true,
    firewall_mode: 'enforce',
    clinical_escalate_red_flags: true,
  });
  const [metrics, setMetrics] = useState<MetricsSnapshot | null>(null);
  const [burst, setBurst] = useState<ChaosBurstSummary | null>(null);
  const [busyToggle, setBusyToggle] = useState(false);
  const [busyBurst, setBusyBurst] = useState(false);
  const [busyPolicy, setBusyPolicy] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);

  const loadState = async () => {
    try {
      const [c, p, m] = await Promise.all([
        apiJson<ChaosState>('/v1/mesh/chaos/state', apiKey),
        apiJson<RuntimePolicy>('/v1/mesh/policy', apiKey),
        apiJson<{ metrics: MetricsSnapshot }>('/v1/mesh/metrics/summary', apiKey),
      ]);
      setChaos(c);
      if (c.last_burst) setBurst(c.last_burst);
      setPolicy(p);
      setMetrics(m.metrics);
    } catch {
      // ignore transient startup polling errors
    }
  };

  useEffect(() => {
    void loadState();
  }, [apiKey]);

  const toggleFault = async () => {
    setBusyToggle(true);
    setStatusMsg(null);
    try {
      const nextVal = !chaos.fault_primary_503;
      const res = await apiJson<ChaosState>('/v1/mesh/chaos/upstream', apiKey, {
        method: 'POST',
        body: JSON.stringify({ fault_primary_503: nextVal }),
      });
      setChaos(res);
      setStatusMsg(
        nextVal
          ? 'Primary upstream HTTP 503 fault injection ENABLED.'
          : 'Primary upstream HTTP 503 fault injection DISABLED (restored).'
      );
      onUpdated();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyToggle(false);
    }
  };

  const runBurst = async () => {
    setBusyBurst(true);
    setStatusMsg(null);
    try {
      const res = await apiJson<ChaosBurstSummary>('/v1/mesh/chaos/burst', apiKey, {
        method: 'POST',
        body: JSON.stringify({ count: 10, workflow: 'chat' }),
      });
      setBurst(res);
      setStatusMsg(
        `Completed 10-request concurrent burst: ${res.served}/${res.requested} served, ${res.dropped} dropped, ${res.failover_count} failovers.`
      );
      await loadState();
      onUpdated();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyBurst(false);
    }
  };

  const savePolicy = async () => {
    setBusyPolicy(true);
    setStatusMsg(null);
    try {
      const updated = await apiJson<RuntimePolicy>('/v1/mesh/policy', apiKey, {
        method: 'POST',
        body: JSON.stringify(policy),
      });
      setPolicy(updated);
      setStatusMsg('Runtime policy thresholds updated.');
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyPolicy(false);
    }
  };

  const totalDist = burst
    ? Math.max(
        1,
        Object.values(burst.backend_distribution).reduce((acc, v) => acc + v, 0)
      )
    : 1;

  return (
    <section id="chaos" aria-label="Chaos and Failover Workspace">
      {metrics && (
        <div className="kpi-grid">
          <div className="kpi-tile">
            <div className="kpi-label">Mesh Requests</div>
            <div className="kpi-value">{metrics.requests_total}</div>
          </div>
          <div className="kpi-tile">
            <div className="kpi-label">Firewall Blocks</div>
            <div className="kpi-value danger">{metrics.firewall_blocks_total}</div>
          </div>
          <div className="kpi-tile">
            <div className="kpi-label">Auto Failovers</div>
            <div className="kpi-value warn" data-testid="kpi-failovers">
              {metrics.failovers_total}
            </div>
          </div>
          <div className="kpi-tile">
            <div className="kpi-label">Abstentions</div>
            <div className="kpi-value warn">{metrics.abstentions_total}</div>
          </div>
          <div className="kpi-tile">
            <div className="kpi-label">Clinical Audits</div>
            <div className="kpi-value ok">{metrics.audit_events_total}</div>
          </div>
          <div className="kpi-tile">
            <div className="kpi-label">Flywheel Runs</div>
            <div className="kpi-value accent">{metrics.flywheel_runs_total}</div>
          </div>
        </div>
      )}

      <div className="grid-equal">
        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Live Chaos &amp; Automated Failover</h2>
            <span className="badge accent">POST /v1/mesh/chaos/*</span>
          </div>

          <div className="toggle-row">
            <div>
              <strong>Inject Primary Upstream HTTP 503 Fault</strong>
              <div style={{ fontSize: 12, color: 'var(--muted)' }}>
                Trips InferLens circuit breaker and fails over live traffic to secondary backend.
              </div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={chaos.fault_primary_503}
              className={`switch-btn ${chaos.fault_primary_503 ? 'on' : ''}`}
              data-testid="chaos-fault-toggle"
              disabled={busyToggle}
              onClick={toggleFault}
            >
              {chaos.fault_primary_503 ? 'FAULT ON' : 'FAULT OFF'}
            </button>
          </div>

          <div className="btn-row">
            <button
              type="button"
              className="btn primary"
              data-testid="chaos-burst-btn"
              disabled={busyBurst}
              onClick={runBurst}
            >
              {busyBurst ? 'Running 10-Request Burst...' : 'Run 10-Request Concurrent Burst'}
            </button>
            <button type="button" className="btn" onClick={() => void loadState()}>
              Refresh Telemetry
            </button>
          </div>

          {statusMsg && (
            <div className="callout ok" data-testid="chaos-status-msg">
              {statusMsg}
            </div>
          )}

          {burst && (
            <div style={{ marginTop: 14 }} data-testid="chaos-burst-results">
              <div className="kpi-grid" style={{ marginBottom: 12 }}>
                <div className="kpi-tile">
                  <div className="kpi-label">Served / Requested</div>
                  <div className="kpi-value ok" data-testid="burst-served">
                    {burst.served}/{burst.requested}
                  </div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">Dropped</div>
                  <div className="kpi-value ok" data-testid="burst-dropped">
                    {burst.dropped}
                  </div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">Failovers</div>
                  <div className="kpi-value warn" data-testid="burst-failovers">
                    {burst.failover_count}
                  </div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">p50 / p95 Latency</div>
                  <div className="kpi-value" style={{ fontSize: 16 }}>
                    {burst.p50_ms} / {burst.p95_ms} ms
                  </div>
                </div>
              </div>

              <div className="section-kicker" style={{ marginBottom: 6 }}>
                Backend Traffic Distribution
              </div>
              {Object.entries(burst.backend_distribution).map(([backend, count]) => {
                const pct = Math.round((count / totalDist) * 100);
                return (
                  <div key={backend} className="bar-row">
                    <div className="bar-meta">
                      <span>{backend}</span>
                      <span>
                        {count} req ({pct}%)
                      </span>
                    </div>
                    <div className="bar-track">
                      <div
                        className={`bar-fill ${backend.includes('secondary') ? 'warn' : 'ok'}`}
                        style={{ width: `${pct}%` }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Runtime Policy Thresholds</h2>
            <span className="badge">POST /v1/mesh/policy</span>
          </div>

          <label className="field-label" htmlFor="policy-topk">
            VeriCite RAG Top-K Retrieval Depth
          </label>
          <input
            id="policy-topk"
            type="number"
            min={1}
            max={20}
            value={policy.rag_top_k}
            onChange={(e) => setPolicy({ ...policy, rag_top_k: Number(e.target.value) || 5 })}
          />

          <label className="field-label" htmlFor="policy-fw-mode">
            TrustPlane Firewall Mode
          </label>
          <select
            id="policy-fw-mode"
            value={policy.firewall_mode}
            onChange={(e) =>
              setPolicy({ ...policy, firewall_mode: e.target.value as 'enforce' | 'audit' })
            }
          >
            <option value="enforce">enforce (Block OWASP injections at Hop 1)</option>
            <option value="audit">audit (Log risk score and continue)</option>
          </select>

          <div className="btn-row" style={{ marginTop: 12 }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
              <input
                type="checkbox"
                checked={policy.abstain_on_low_support}
                onChange={(e) =>
                  setPolicy({ ...policy, abstain_on_low_support: e.target.checked })
                }
              />
              Abstain on low RAG support
            </label>
            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
              <input
                type="checkbox"
                checked={policy.clinical_escalate_red_flags}
                onChange={(e) =>
                  setPolicy({ ...policy, clinical_escalate_red_flags: e.target.checked })
                }
              />
              Escalate clinical red flags
            </label>
          </div>

          <div className="btn-row">
            <button
              type="button"
              className="btn primary"
              data-testid="save-policy-btn"
              disabled={busyPolicy}
              onClick={savePolicy}
            >
              {busyPolicy ? 'Saving Policy...' : 'Apply Runtime Policy'}
            </button>
          </div>

          {metrics && Object.keys(metrics.hops).length > 0 && (
            <div style={{ marginTop: 16 }}>
              <div className="section-kicker" style={{ marginBottom: 6 }}>
                Per-Hop Prometheus Latency Summary
              </div>
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>Hop Service</th>
                      <th>Calls</th>
                      <th>p50 ms</th>
                      <th>p95 ms</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(metrics.hops).map(([hop, st]) => (
                      <tr key={hop}>
                        <td className="mono">{hop}</td>
                        <td className="mono">{st.count}</td>
                        <td className="mono">{(st.p50_ms ?? st.avg_ms).toFixed(1)}</td>
                        <td className="mono">{(st.p95_ms ?? st.avg_ms).toFixed(1)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      </div>
    </section>
  );
};
