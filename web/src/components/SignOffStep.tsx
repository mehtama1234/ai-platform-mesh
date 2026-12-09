import React, { useEffect, useState } from 'react';
import {
  apiJson,
  consumeSsePost,
  HitlCase,
  MultiRoleSignoffs,
  RoleSignoffItem,
  SseEvent,
  VaultVerifyResult,
} from '../api';

interface SignOffStepProps {
  apiKey: string;
  techMode: boolean;
  onRefreshOverview: () => void;
}

const DEFAULT_SIGNERS: Record<RoleSignoffItem['role_id'], string> = {
  security_reviewer: 'Alex Rivera (Security)',
  clinical_lead: 'Dr. Maya Lin (Attending)',
  compliance_officer: 'Jordan Patel (Compliance)',
};

const DEFAULT_RATIONALES: Record<RoleSignoffItem['role_id'], string> = {
  security_reviewer: 'Verified all personal identifiers were scrubbed and no prompt trickery passed Station 1.',
  clinical_lead: 'Immediate cardiac evaluation and attending physician review ordered; autonomous discharge overridden.',
  compliance_officer: 'Confirmed tamper-evident Merkle audit chain is intact and ready for 21 CFR Part 11 export.',
};

export const SignOffStep: React.FC<SignOffStepProps> = ({
  apiKey,
  techMode,
  onRefreshOverview,
}) => {
  const clinicalKey = 'mesh-key-clinical-dev';
  const [cases, setCases] = useState<HitlCase[]>([]);
  const [selectedCaseId, setSelectedCaseId] = useState<string>('');
  const [signoffs, setSignoffs] = useState<MultiRoleSignoffs | null>(null);
  const [selectedRole, setSelectedRole] =
    useState<RoleSignoffItem['role_id']>('clinical_lead');
  const [signerName, setSignerName] = useState<string>(DEFAULT_SIGNERS.clinical_lead);
  const [decision, setDecision] = useState<'APPROVED' | 'OVERRIDDEN' | 'ESCALATED'>('OVERRIDDEN');
  const [rationale, setRationale] = useState<string>(DEFAULT_RATIONALES.clinical_lead);
  const [vault, setVault] = useState<VaultVerifyResult | null>(null);
  const [exportUrl, setExportUrl] = useState<string | null>(null);
  const [exportFilename, setExportFilename] = useState<string | null>(null);
  const [busyCase, setBusyCase] = useState(false);
  const [busyStamp, setBusyStamp] = useState(false);
  const [stampFeedback, setStampFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Learning Loop (Flywheel) state
  const [flyBusy, setFlyBusy] = useState(false);
  const [flyStage, setFlyStage] = useState<string | null>(null);
  const [flyResult, setFlyResult] = useState<Record<string, unknown> | null>(null);

  const loadQueueAndVault = async (preferCaseId?: string) => {
    try {
      const [qRes, vRes] = await Promise.all([
        apiJson<{ count: number; cases: HitlCase[] }>('/v1/mesh/hitl/queue', clinicalKey),
        apiJson<VaultVerifyResult>('/v1/mesh/hitl/verify', clinicalKey),
      ]);
      const list = qRes.cases ?? [];
      setCases(list);
      setVault(vRes);
      const targetId = preferCaseId || selectedCaseId || list[0]?.case_id || '';
      if (targetId) {
        setSelectedCaseId(targetId);
        const sRes = await apiJson<MultiRoleSignoffs>(
          `/v1/mesh/signoffs/${targetId}`,
          clinicalKey
        );
        setSignoffs(sRes);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  useEffect(() => {
    loadQueueAndVault();
  }, [apiKey]);

  const selectCase = async (cid: string) => {
    setSelectedCaseId(cid);
    setStampFeedback(null);
    try {
      const sRes = await apiJson<MultiRoleSignoffs>(`/v1/mesh/signoffs/${cid}`, clinicalKey);
      setSignoffs(sRes);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const selectRole = (roleId: RoleSignoffItem['role_id']) => {
    setSelectedRole(roleId);
    setSignerName(DEFAULT_SIGNERS[roleId]);
    setDecision(roleId === 'clinical_lead' ? 'OVERRIDDEN' : 'APPROVED');
    setRationale(DEFAULT_RATIONALES[roleId]);
  };

  const queueSampleCase = async () => {
    setBusyCase(true);
    setError(null);
    try {
      const res = await apiJson<{ clinical?: { case_id?: string } }>(
        '/v1/mesh/execute',
        clinicalKey,
        {
          method: 'POST',
          body: JSON.stringify({
            workflow: 'clinical',
            prompt:
              'Pt: Evelyn Mercer, MRN-449102, DOB 11/02/1958, Phone 555-801-4422. Sudden onset substernal crushing chest pain radiating to left arm with diaphoresis.',
            vitals: {
              heart_rate: 112,
              systolic_bp: 164,
              spo2: 94.0,
              temp_c: 37.0,
              resp_rate: 24,
            },
          }),
        }
      );
      const cid = res.clinical?.case_id;
      await loadQueueAndVault(cid);
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyCase(false);
    }
  };

  const stampRole = async () => {
    if (!selectedCaseId) return;
    setBusyStamp(true);
    setError(null);
    try {
      const res = await apiJson<MultiRoleSignoffs>(
        `/v1/mesh/signoffs/${selectedCaseId}/stamp`,
        clinicalKey,
        {
          method: 'POST',
          body: JSON.stringify({
            role_id: selectedRole,
            signer_name: signerName,
            decision,
            rationale,
            clinician_disposition:
              selectedRole === 'clinical_lead'
                ? 'Immediate ED resuscitation bay + STAT 12-lead ECG'
                : undefined,
          }),
        }
      );
      setSignoffs(res);
      setCases((prev) =>
        prev.map((c) =>
          c.case_id === selectedCaseId ? { ...c, multi_role_status: res } : c
        )
      );
      setStampFeedback(
        `Stamped ${selectedRole.replace('_', ' ')} (${decision}) · ${res.signed_count} of ${res.total_roles} human roles signed.`
      );
      const vRes = await apiJson<VaultVerifyResult>('/v1/mesh/hitl/verify', clinicalKey);
      setVault(vRes);
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyStamp(false);
    }
  };

  const exportBundle = async () => {
    setError(null);
    try {
      const res = await apiJson<{ filename?: string; download_url?: string }>(
        '/v1/mesh/hitl/export',
        clinicalKey,
        { method: 'POST', body: JSON.stringify({}) }
      );
      if (res.download_url) {
        setExportUrl(`${res.download_url}?api_key=${encodeURIComponent(clinicalKey)}`);
        setExportFilename(res.filename ?? 'audit_proof_packet.zip');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const runLearningLoop = async () => {
    setFlyBusy(true);
    setFlyStage('Collecting human corrections…');
    setError(null);
    try {
      await consumeSsePost(
        '/v1/mesh/flywheel/stream',
        clinicalKey,
        { include_clinical_overrides: true, epochs: 40 },
        (ev: SseEvent) => {
          if (ev.event === 'overrides_collected') {
            setFlyStage('Checking for duplicates and data leakage…');
          } else if (ev.event === 'hygiene_audited') {
            setFlyStage('Running CPU preference check…');
          } else if (ev.event === 'done') {
            setFlyStage('Completed');
            setFlyResult(ev.data);
          }
        }
      );
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setFlyBusy(false);
    }
  };

  const signedCount = signoffs?.signed_count ?? 0;
  const totalRoles = signoffs?.total_roles ?? 3;
  const roles = signoffs?.roles ?? [
    {
      role_id: 'security_reviewer' as const,
      role_label: 'Security Reviewer',
      checks: 'Confirms personal details were scrubbed and no prompt trickery slipped through.',
      code: 'SEC-DLP-01',
      status: 'WAITING' as const,
      signer_name: null,
      decision: null,
      rationale: null,
      signed_at: null,
      signature_digest: null,
    },
    {
      role_id: 'clinical_lead' as const,
      role_label: 'Clinical / Domain Lead',
      checks: 'Verifies medical facts, vital signs, and care plan before release.',
      code: 'CLIN-MD-02',
      status: 'WAITING' as const,
      signer_name: null,
      decision: null,
      rationale: null,
      signed_at: null,
      signature_digest: null,
    },
    {
      role_id: 'compliance_officer' as const,
      role_label: 'Compliance Officer',
      checks: 'Confirms the tamper-evident audit chain is intact and ready for inspection.',
      code: 'CFR11-QA-03',
      status: 'WAITING' as const,
      signer_name: null,
      decision: null,
      rationale: null,
      signed_at: null,
      signature_digest: null,
    },
  ];

  const vaultValid = Boolean(vault?.valid);
  const uncleanedPct = Math.round(Number(flyResult?.uncleaned_win_rate ?? 0) * 100);
  const cleanedPct = Math.round(Number(flyResult?.cleaned_win_rate ?? 0) * 100);

  return (
    <section aria-labelledby="step4-heading">
      <div className="signoff-header-bar">
        <div>
          <p className="hero-kicker">
            {techMode ? 'MULTI-ROLE 21 CFR PART 11 VAULT + HOP 5 DPO FLYWHEEL' : 'WHO STILL NEEDS TO SIGN OFF, AND HOW DOES IT IMPROVE?'}
          </p>
          <h1 id="step4-heading" className="hero-title" style={{ marginBottom: 0 }}>
            {techMode ? (
              <>
                Three-role electronic sign-off &amp; <em>closed-loop preference check</em>
              </>
            ) : (
              <>
                Three independent human stamps <em>before anything is released</em>
              </>
            )}
          </h1>
        </div>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <span
            className={`status-chip ${signedCount === totalRoles ? 'state-verified' : 'state-waiting'}`}
            data-testid="signoff-count-header"
          >
            {signedCount === totalRoles ? '●' : '○'} {signedCount} of {totalRoles} human roles signed
          </span>
          <span
            className={`status-chip ${vaultValid ? 'state-verified' : 'state-waiting'}`}
            data-testid="merkle-vault-badge"
          >
            {vaultValid
              ? techMode
                ? `MERKLE VAULT VALID (${vault?.vault?.event_count ?? 0} events)`
                : '● Proof chain intact'
              : '○ Checking proof chain'}
          </span>
        </div>
      </div>

      {/* Case Selector Strip */}
      <div className="plate plate--sand" style={{ marginBottom: 16 }}>
        <div className="hero-actions" style={{ justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <label htmlFor="case-select" style={{ fontFamily: 'var(--font-label)', fontWeight: 600 }}>
              Active review case:
            </label>
            <select
              id="case-select"
              className="context-strip__select"
              data-testid="hitl-case-list"
              value={selectedCaseId}
              onChange={(e) => selectCase(e.target.value)}
            >
              {cases.length === 0 && <option value="">No cases queued yet</option>}
              {cases.map((c) => (
                <option key={c.case_id} value={c.case_id}>
                  {c.case_id} · {c.triage?.acuity ?? 'REVIEW'} ({c.multi_role_status?.signed_count ?? 0}/3 signed)
                </option>
              ))}
            </select>
          </div>
          <button
            type="button"
            className="btn-ink"
            data-testid="queue-demo-case-btn"
            disabled={busyCase}
            onClick={queueSampleCase}
          >
            {busyCase ? 'Adding sample note…' : '+ Add sample clinical note'}
          </button>
        </div>
      </div>

      {/* 3 Tactile Circular Stamp Seals */}
      <div className="stamp-grid">
        {roles.map((r) => {
          const isSigned = r.status === 'SIGNED';
          const isSelected = selectedRole === r.role_id;
          return (
            <div
              key={r.role_id}
              className={`stamp-card ${isSigned ? 'state-verified' : 'state-waiting'}`}
              style={{
                outline: isSelected ? '2px solid var(--ink)' : undefined,
                outlineOffset: isSelected ? '-2px' : undefined,
              }}
            >
              <button
                type="button"
                className={`stamp-seal ${isSigned ? 'stamp-seal--signed' : 'stamp-seal--waiting'}`}
                data-testid={`stamp-seal-${r.role_id}`}
                onClick={() => selectRole(r.role_id)}
              >
                <span className="stamp-seal__status">
                  {isSigned ? 'STAMPED' : 'WAITING'}
                </span>
                <span className="stamp-seal__name">{r.role_label}</span>
                <span className="stamp-seal__meta">
                  {isSigned
                    ? r.decision ?? 'SIGNED'
                    : techMode
                    ? r.code
                    : 'Click to stamp'}
                </span>
              </button>

              <p style={{ margin: 0, fontSize: 14, color: 'var(--muted)' }}>{r.checks}</p>

              {isSigned ? (
                <div style={{ fontSize: 14, fontFamily: 'var(--font-mono)', color: 'var(--ink)' }}>
                  <div>{r.signer_name}</div>
                  {r.signature_digest && (
                    <div style={{ color: 'var(--muted)' }}>
                      Digest: {r.signature_digest.slice(0, 12)}…
                    </div>
                  )}
                </div>
              ) : (
                <span className="status-chip state-waiting">
                  Waiting on {r.role_label}
                </span>
              )}
            </div>
          );
        })}
      </div>

      {/* Lower Grid: Stamp Action + Proof Packet | Learning Loop */}
      <div className="signoff-lower-grid">
        <div className="plate">
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                Stamp as {roles.find((r) => r.role_id === selectedRole)?.role_label}
              </h2>
              <p className="plate__sub">
                Records your named stamp in the durable ledger and seals it in the tamper-evident vault.
              </p>
            </div>
          </div>

          <div className="field-group">
            <label htmlFor="signer-name">Your name</label>
            <input
              id="signer-name"
              className="field-input"
              value={signerName}
              onChange={(e) => setSignerName(e.target.value)}
            />
          </div>

          <div className="field-group">
            <label htmlFor="hitl-decision">Decision</label>
            <select
              id="hitl-decision"
              className="field-input"
              data-testid="hitl-decision-select"
              value={decision}
              onChange={(e) =>
                setDecision(e.target.value as 'APPROVED' | 'OVERRIDDEN' | 'ESCALATED')
              }
            >
              <option value="APPROVED">Approved as drafted</option>
              <option value="OVERRIDDEN">Overridden by human specialist</option>
              <option value="ESCALATED">Escalated for urgent review</option>
            </select>
          </div>

          <div className="field-group">
            <label htmlFor="hitl-rationale">Plain-English rationale</label>
            <textarea
              id="hitl-rationale"
              className="prompt-input"
              style={{ minHeight: 68 }}
              value={rationale}
              onChange={(e) => setRationale(e.target.value)}
            />
          </div>

          <div className="hero-actions">
            <button
              type="button"
              className="btn-rust"
              data-testid="stamp-submit-btn"
              disabled={busyStamp || !selectedCaseId}
              onClick={stampRole}
            >
              {busyStamp
                ? 'Sealing stamp…'
                : `Stamp ${roles.find((r) => r.role_id === selectedRole)?.role_label}`}
            </button>
            <button
              type="button"
              className="btn-ink"
              data-testid="export-packet-btn"
              onClick={exportBundle}
            >
              {techMode ? 'Export 21 CFR Part 11 ZIP' : 'Prepare proof packet'}
            </button>
          </div>

          {stampFeedback && (
            <div
              className="plate state-verified"
              style={{ marginTop: 12 }}
              data-testid="hitl-feedback"
            >
              {stampFeedback}
            </div>
          )}

          {exportUrl && (
            <div className="plate state-verified" style={{ marginTop: 12 }}>
              <strong>Proof packet ready:</strong>{' '}
              <a
                href={exportUrl}
                download={exportFilename ?? 'audit_proof_packet.zip'}
                style={{ color: 'var(--ink)', fontWeight: 600 }}
              >
                Download {exportFilename}
              </a>
              <p style={{ margin: '4px 0 0', fontSize: 14, color: 'var(--muted)' }}>
                Includes signed review records, Merkle chain root, and verification receipt.
              </p>
            </div>
          )}

          {error && (
            <div className="plate state-conflict" style={{ marginTop: 12 }}>
              {error}
            </div>
          )}
        </div>

        {/* Closed-Loop Learning (Hop 5 Flywheel) */}
        <div className="plate">
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                {techMode ? 'Hop 5 · DataForge Align DPO Flywheel' : 'How the system learns from human corrections'}
              </h2>
              <p className="plate__sub">
                Cleans duplicate or leaked examples from human overrides, then measures accuracy before and after.
              </p>
            </div>
          </div>

          <div className="hero-actions">
            <button
              type="button"
              className="btn-ink"
              data-testid="run-flywheel-btn"
              disabled={flyBusy}
              onClick={runLearningLoop}
            >
              {flyBusy
                ? flyStage ?? 'Learning…'
                : techMode
                ? 'Run Hop 5 DPO Flywheel (SSE)'
                : 'Learn from human corrections'}
            </button>
          </div>

          {flyResult ? (
            <div style={{ marginTop: 14 }} data-testid="flywheel-result">
              <div className="acc-bars">
                <div className="acc-bar__row">
                  <div className="acc-bar__head">
                    <span>Before cleaning human notes</span>
                    <span>{uncleanedPct}%</span>
                  </div>
                  <div className="acc-bar__track">
                    <div
                      className="acc-bar__fill--before"
                      style={{ width: `${Math.max(6, uncleanedPct)}%` }}
                    />
                  </div>
                </div>
                <div className="acc-bar__row">
                  <div className="acc-bar__head">
                    <span>After cleaning duplicates &amp; leakage</span>
                    <span data-testid="flywheel-cleaned-winrate">{cleanedPct}%</span>
                  </div>
                  <div className="acc-bar__track">
                    <div
                      className="acc-bar__fill--after"
                      style={{ width: `${Math.max(6, cleanedPct)}%` }}
                    />
                  </div>
                </div>
              </div>

              <div className="mono-box" style={{ marginTop: 12 }}>
                <div>
                  Ledger receipt:{' '}
                  <span data-testid="flywheel-ledger-hash">
                    {String(flyResult.ledger_entry_hash ?? 'recorded')}
                  </span>
                </div>
                {techMode && (
                  <div>
                    best_beta={String(flyResult.best_beta ?? 0.1)} · kl=
                    {String(flyResult.kl_divergence ?? 0)} · cleaned=
                    {String(flyResult.cleaned_records_count ?? 0)}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <div className="plate state-unrun" style={{ marginTop: 14 }}>
              <strong>Not yet run</strong>
              <p style={{ margin: '4px 0 0', fontSize: 14, color: 'var(--muted)' }}>
                Click above after stamping a case to see before-and-after accuracy on cleaned preference pairs.
              </p>
            </div>
          )}

          <div className="boundary-box" style={{ marginTop: 14 }}>
            <h3 className="boundary-box__title">Honest scope note</h3>
            <p style={{ margin: 0, fontSize: 14, color: 'var(--muted)' }}>
              CPU preference smoke run — verifies dataset hygiene and reward direction in seconds, not a full GPU model fine-tune.
            </p>
          </div>
        </div>
      </div>
    </section>
  );
};
