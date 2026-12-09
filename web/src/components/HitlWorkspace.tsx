import React, { useEffect, useState } from 'react';
import { apiJson, HitlCase, VaultVerifyResult } from '../api';

interface Props {
  apiKey: string;
  onUpdated: () => void;
}

export const HitlWorkspace: React.FC<Props> = ({ apiKey, onUpdated }) => {
  const [cases, setCases] = useState<HitlCase[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [vault, setVault] = useState<VaultVerifyResult | null>(null);
  const [decision, setDecision] = useState<'APPROVED' | 'OVERRIDDEN' | 'ESCALATED'>('OVERRIDDEN');
  const [signerName, setSignerName] = useState('Dr. Maya Lin');
  const [signerRole, setSignerRole] = useState('Attending Physician');
  const [rationale, setRationale] = useState(
    'Acute substernal chest pain with diaphoresis requires immediate cath-lab activation and attending review.'
  );
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [exportInfo, setExportInfo] = useState<{ filename: string; download_url: string } | null>(null);

  const loadQueueAndVault = async () => {
    try {
      const [q, v] = await Promise.all([
        apiJson<{ count: number; cases: HitlCase[] }>('/v1/mesh/hitl/queue', apiKey),
        apiJson<VaultVerifyResult>('/v1/mesh/hitl/verify', apiKey),
      ]);
      const list = q.cases || [];
      setCases(list);
      setVault(v);
      if (list.length > 0 && (!selectedId || !list.some((c) => c.case_id === selectedId))) {
        setSelectedId(list[0].case_id);
      }
    } catch {
      // ignore transient polling error
    }
  };

  useEffect(() => {
    void loadQueueAndVault();
  }, [apiKey]);

  const queueDemoCase = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await apiJson<Record<string, unknown>>('/v1/mesh/execute', apiKey, {
        method: 'POST',
        body: JSON.stringify({
          workflow: 'clinical',
          prompt:
            'Pt: Evelyn Mercer, MRN-449102, DOB 11/02/1958, Phone 555-801-4422. Sudden onset substernal crushing chest pain radiating to left arm with diaphoresis.',
          vitals: {
            heart_rate: 112,
            systolic_bp: 164,
            diastolic_bp: 98,
            spo2: 94.0,
            temp_c: 37.0,
            resp_rate: 24,
          },
        }),
      });
      const clin = res.clinical as Record<string, unknown> | undefined;
      if (clin?.case_id) {
        setSelectedId(String(clin.case_id));
      }
      setFeedback('Clinical triage case queued with HIPAA Safe Harbor PHI redaction.');
      await loadQueueAndVault();
      onUpdated();
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const submitSignature = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedId) return;
    setBusy(true);
    setFeedback(null);
    try {
      const res = await apiJson<Record<string, unknown>>(
        `/v1/mesh/hitl/${encodeURIComponent(selectedId)}/sign`,
        apiKey,
        {
          method: 'POST',
          body: JSON.stringify({
            decision,
            signer_name: signerName,
            signer_role: signerRole,
            signer_id: 'MD-4410',
            rationale,
            clinician_disposition: rationale,
          }),
        }
      );
      const digest = String(res.signature_digest || 'recorded');
      setFeedback(`Case ${selectedId} signed (${decision}). Digest: ${digest.slice(0, 18)}...`);
      await loadQueueAndVault();
      onUpdated();
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const exportBundle = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await apiJson<{ filename: string; download_url: string }>(
        '/v1/mesh/hitl/export',
        apiKey,
        { method: 'POST', body: JSON.stringify({}) }
      );
      setExportInfo(res);
      setFeedback(`21 CFR Part 11 inspection ZIP generated: ${res.filename}`);
      onUpdated();
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const selectedCase = cases.find((c) => c.case_id === selectedId) || null;
  const vaultValid = Boolean(vault?.valid);

  return (
    <section id="hitl" aria-label="Clinician HITL and Audit Vault Workspace">
      <div className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">21 CFR Part 11 Merkle Audit Vault</h2>
            <div className="section-kicker">Tamper-Evident Hash Chain &amp; Inspection Export</div>
          </div>
          <div className="btn-row" style={{ marginTop: 0 }}>
            <span
              className={`badge ${vaultValid ? 'ok' : 'danger'}`}
              data-testid="merkle-vault-badge"
            >
              MERKLE VAULT: {vault ? (vaultValid ? 'VALID' : 'INVALID') : 'CHECKING'}
            </span>
            <button
              type="button"
              className="btn"
              data-testid="queue-demo-case-btn"
              disabled={busy}
              onClick={queueDemoCase}
            >
              Queue Clinical Case
            </button>
            <button
              type="button"
              className="btn primary"
              data-testid="export-cfr11-btn"
              disabled={busy}
              onClick={exportBundle}
            >
              Export 21 CFR Part 11 ZIP
            </button>
          </div>
        </div>

        {vault?.vault && (
          <div className="kpi-grid" style={{ marginBottom: 0 }}>
            <div className="kpi-tile">
              <div className="kpi-label">Vault Events</div>
              <div className="kpi-value">{vault.vault.event_count}</div>
            </div>
            <div className="kpi-tile">
              <div className="kpi-label">Merkle Root</div>
              <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>
                {vault.vault.merkle_root?.slice(0, 24) || '—'}
              </div>
            </div>
            <div className="kpi-tile">
              <div className="kpi-label">Head Hash</div>
              <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>
                {vault.vault.head_hash?.slice(0, 24) || '—'}
              </div>
            </div>
          </div>
        )}

        {exportInfo && (
          <div className="callout ok" style={{ marginTop: 12 }}>
            Bundle ready:{' '}
            <a
              href={`${exportInfo.download_url}?api_key=${encodeURIComponent(apiKey)}`}
              className="mono"
              style={{ color: 'var(--accent)', fontWeight: 700 }}
            >
              {exportInfo.filename}
            </a>
          </div>
        )}
      </div>

      <div className="grid-equal">
        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Clinician Review Queue</h2>
            <span className="badge">{cases.length} cases</span>
          </div>

          {cases.length === 0 ? (
            <div className="callout">
              No clinical cases in queue yet. Click <strong>Queue Clinical Case</strong> above or
              run a Clinical Note in Live Execution.
            </div>
          ) : (
            <div data-testid="hitl-case-list">
              {cases.map((c) => (
                <div
                  key={c.case_id}
                  className={`case-item ${c.case_id === selectedId ? 'selected' : ''}`}
                  data-testid={`hitl-case-${c.case_id}`}
                  onClick={() => setSelectedId(c.case_id)}
                >
                  <div className="card-head" style={{ marginBottom: 6 }}>
                    <strong className="mono">{c.case_id}</strong>
                    <div style={{ display: 'flex', gap: 6 }}>
                      <span className="badge warn">{c.triage?.acuity || 'TRIAGE'}</span>
                      <span className={`badge ${c.status === 'SIGNED' || (c.signatures?.length || 0) > 0 ? 'ok' : 'accent'}`}>
                        {c.status}
                      </span>
                    </div>
                  </div>
                  <div className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                    {c.sanitized_note.slice(0, 140)}
                    {c.sanitized_note.length > 140 ? '…' : ''}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="card-head">
            <h2 className="card-title">Electronic Sign-Off (21 CFR Part 11)</h2>
            <span className="badge">POST /v1/mesh/hitl/{'{case_id}'}/sign</span>
          </div>

          {selectedCase ? (
            <form onSubmit={submitSignature}>
              <div className="section-kicker">Selected Case: {selectedCase.case_id}</div>
              <pre className="code-box">{selectedCase.sanitized_note}</pre>

              <label className="field-label" htmlFor="hitl-decision">
                Clinician Decision
              </label>
              <select
                id="hitl-decision"
                data-testid="hitl-decision-select"
                value={decision}
                onChange={(e) =>
                  setDecision(e.target.value as 'APPROVED' | 'OVERRIDDEN' | 'ESCALATED')
                }
              >
                <option value="APPROVED">APPROVED</option>
                <option value="OVERRIDDEN">OVERRIDDEN</option>
                <option value="ESCALATED">ESCALATED</option>
              </select>

              <label className="field-label" htmlFor="hitl-signer-name">
                Signer Full Name
              </label>
              <input
                id="hitl-signer-name"
                type="text"
                value={signerName}
                onChange={(e) => setSignerName(e.target.value)}
                required
              />

              <label className="field-label" htmlFor="hitl-signer-role">
                Signer Clinical Role
              </label>
              <input
                id="hitl-signer-role"
                type="text"
                value={signerRole}
                onChange={(e) => setSignerRole(e.target.value)}
                required
              />

              <label className="field-label" htmlFor="hitl-rationale">
                Mandatory Clinical Rationale (min 10 chars)
              </label>
              <textarea
                id="hitl-rationale"
                data-testid="hitl-rationale-input"
                value={rationale}
                onChange={(e) => setRationale(e.target.value)}
                required
              />

              <div className="btn-row">
                <button
                  type="submit"
                  className="btn ok"
                  data-testid="hitl-sign-submit"
                  disabled={busy || rationale.trim().length < 10}
                >
                  {busy ? 'Signing...' : 'Submit Electronic Signature'}
                </button>
              </div>
            </form>
          ) : (
            <div className="callout">Select a clinical case on the left to review and sign.</div>
          )}

          {feedback && (
            <div className="callout ok" data-testid="hitl-feedback">
              {feedback}
            </div>
          )}
        </div>
      </div>
    </section>
  );
};
