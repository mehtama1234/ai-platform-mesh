import React, { useEffect, useState } from 'react';
import { apiJson, consumeSsePost, SseEvent, TraceRecord } from '../api';

interface Props {
  apiKey: string;
  onUpdated: () => void;
}

export const FlywheelWorkspace: React.FC<Props> = ({ apiKey, onUpdated }) => {
  const [running, setRunning] = useState(false);
  const [events, setEvents] = useState<SseEvent[]>([]);
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const [traces, setTraces] = useState<TraceRecord[]>([]);
  const [selectedTrace, setSelectedTrace] = useState<TraceRecord | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const loadTraces = async () => {
    try {
      const res = await apiJson<{ traces: TraceRecord[] }>('/v1/mesh/traces?limit=20', apiKey);
      setTraces(res.traces || []);
    } catch {
      // ignore transient error
    }
  };

  useEffect(() => {
    void loadTraces();
  }, [apiKey]);

  const inspectTrace = async (traceId: string) => {
    try {
      const detail = await apiJson<TraceRecord>(
        `/v1/mesh/traces/${encodeURIComponent(traceId)}`,
        apiKey
      );
      setSelectedTrace(detail);
    } catch {
      // ignore
    }
  };

  const runFlywheel = async () => {
    setRunning(true);
    setErrorMsg(null);
    setEvents([]);
    setResult(null);
    try {
      await consumeSsePost(
        '/v1/mesh/flywheel/stream',
        apiKey,
        { include_clinical_overrides: true, epochs: 40, beta_sweep: [0.05, 0.1, 0.25] },
        (ev) => {
          setEvents((prev) => [...prev, ev]);
          if (ev.event === 'done') {
            setResult(ev.data);
          }
        }
      );
      await loadTraces();
      onUpdated();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(false);
    }
  };

  const uncleanedPct = Math.round(Number(result?.uncleaned_win_rate ?? 0) * 100);
  const cleanedPct = Math.round(Number(result?.cleaned_win_rate ?? 0) * 100);

  return (
    <section id="flywheel" aria-label="DPO Flywheel and Trace Ledger Workspace">
      <div className="grid-equal">
        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Closed-Loop DPO Alignment Flywheel</h2>
            <span className="badge accent">POST /v1/mesh/flywheel/stream</span>
          </div>
          <p style={{ margin: '0 0 12px', color: 'var(--muted)', fontSize: 13 }}>
            Collects signed clinician overrides from Clinical Audit Workbench, runs DataForge Align
            deduplication and leakage hygiene audits, and executes a DPO beta sweep with a
            hash-chained ablation ledger entry.
          </p>

          <div className="btn-row" style={{ marginTop: 0 }}>
            <button
              type="button"
              className="btn primary"
              data-testid="run-flywheel-btn"
              disabled={running}
              onClick={runFlywheel}
            >
              {running ? 'Running Live Flywheel Stream...' : 'Run Closed-Loop DPO Flywheel'}
            </button>
          </div>

          {errorMsg && (
            <div className="callout danger" role="alert">
              {errorMsg}
            </div>
          )}

          {result && (
            <div style={{ marginTop: 14 }} data-testid="flywheel-result">
              <div className="kpi-grid" style={{ marginBottom: 12 }}>
                <div className="kpi-tile">
                  <div className="kpi-label">Cleaned Win Rate</div>
                  <div className="kpi-value ok" data-testid="flywheel-cleaned-winrate">
                    {cleanedPct}%
                  </div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">Best Beta</div>
                  <div className="kpi-value">{Number(result.best_beta ?? 0.1).toFixed(2)}</div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">KL Divergence</div>
                  <div className="kpi-value">{Number(result.kl_divergence ?? 0).toFixed(4)}</div>
                </div>
                <div className="kpi-tile">
                  <div className="kpi-label">Clinical Overrides</div>
                  <div className="kpi-value accent">{Number(result.source_cases_count ?? 0)}</div>
                </div>
              </div>

              <div className="bar-row">
                <div className="bar-meta">
                  <span>Uncleaned Holdout Win Rate</span>
                  <span>{uncleanedPct}%</span>
                </div>
                <div className="bar-track">
                  <div className="bar-fill warn" style={{ width: `${uncleanedPct}%` }} />
                </div>
              </div>

              <div className="bar-row">
                <div className="bar-meta">
                  <span>Cleaned Holdout Win Rate</span>
                  <span>{cleanedPct}%</span>
                </div>
                <div className="bar-track">
                  <div className="bar-fill ok" style={{ width: `${cleanedPct}%` }} />
                </div>
              </div>

              <div className="callout ok">
                <div className="section-kicker">Hash-Chained Ablation Ledger Entry</div>
                <div className="mono" style={{ fontSize: 12, marginTop: 4 }} data-testid="flywheel-ledger-hash">
                  {String(result.ledger_entry_id || 'entry')} · {String(result.ledger_entry_hash || '')}
                </div>
              </div>
            </div>
          )}

          <div style={{ marginTop: 12 }}>
            <div className="section-kicker" style={{ marginBottom: 6 }}>
              Flywheel SSE Progress
            </div>
            <div className="event-feed" data-testid="flywheel-event-feed">
              {events.length === 0 ? (
                <div className="mono" style={{ color: 'var(--muted)', fontSize: 12 }}>
                  Trigger a flywheel run to stream hygiene and DPO training progress.
                </div>
              ) : (
                events.map((ev, i) => (
                  <div key={i} className="event-row">
                    <span>
                      <strong>{ev.event}</strong>
                      {ev.data.run_id ? ` · ${String(ev.data.run_id)}` : ''}
                    </span>
                    {ev.data.cleaned_win_rate != null && (
                      <span>win={Math.round(Number(ev.data.cleaned_win_rate) * 100)}%</span>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </div>

        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Tenant-Isolated Trace Ledger</h2>
            <button type="button" className="btn" onClick={() => void loadTraces()}>
              Refresh
            </button>
          </div>

          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>Trace ID</th>
                  <th>Workflow</th>
                  <th>Outcome</th>
                  <th>Backend</th>
                  <th>Total ms</th>
                </tr>
              </thead>
              <tbody>
                {traces.length === 0 ? (
                  <tr>
                    <td colSpan={5} style={{ color: 'var(--muted)' }}>
                      No traces recorded for this tenant yet.
                    </td>
                  </tr>
                ) : (
                  traces.map((t) => (
                    <tr
                      key={t.trace_id}
                      className={`clickable ${selectedTrace?.trace_id === t.trace_id ? 'selected-row' : ''}`}
                      onClick={() => void inspectTrace(t.trace_id)}
                    >
                      <td className="mono">{t.trace_id.slice(0, 10)}…</td>
                      <td className="mono">{t.workflow}</td>
                      <td>
                        <span
                          className={`badge ${
                            t.outcome === 'BLOCKED_BY_FIREWALL'
                              ? 'danger'
                              : t.outcome === 'ABSTAINED'
                                ? 'warn'
                                : 'ok'
                          }`}
                        >
                          {t.outcome}
                        </span>
                      </td>
                      <td className="mono">{t.inferlens_backend || '—'}</td>
                      <td className="mono">{Number(t.total_latency_ms).toFixed(1)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>

          {selectedTrace && (
            <div style={{ marginTop: 14 }} data-testid="trace-span-waterfall">
              <div className="section-kicker" style={{ marginBottom: 6 }}>
                Span Waterfall — {selectedTrace.trace_id.slice(0, 16)}…
              </div>
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>Hop</th>
                      <th>Status</th>
                      <th>Outcome</th>
                      <th>Latency</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedTrace.spans.map((sp) => (
                      <tr key={sp.span_id}>
                        <td className="mono">{sp.hop_name}</td>
                        <td className="mono">{sp.status_code}</td>
                        <td className="mono">{sp.outcome}</td>
                        <td className="mono">{Number(sp.latency_ms).toFixed(1)} ms</td>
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
