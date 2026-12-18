import React, { useEffect, useState } from 'react';
import {
  apiJson,
  consumeSsePost,
  HitlCase,
  MultiRoleSignoffs,
  PolicyHistoryResponse,
  PolicyVersionRecord,
  ReplayDiffReport,
  ReplayTraceComparison,
  RoleSignoffItem,
  RuntimePolicy,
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

const OUTCOME_PLAIN: Record<string, string> = {
  BLOCKED_BY_FIREWALL: 'Blocked at door',
  ABSTAINED: 'Held (low evidence)',
  GROUNDED: 'Answered with sources',
  CLINICAL_QUEUED: 'Queued for doctor',
  CLINICAL_ESCALATED: 'Escalated urgently',
  COMPLETED: 'Answered',
};

function formatOutcome(code: string, techMode: boolean): string {
  if (techMode) return code;
  return OUTCOME_PLAIN[code] ?? code;
}

function formatRecommendation(code: string, techMode: boolean): string {
  if (techMode) return code;
  if (code === 'SAFE_TO_PROMOTE') return 'Safe to apply — zero outcomes changed';
  if (code === 'HIGH_IMPACT_BLOCK') return 'High impact — review changed blocks first';
  return 'Review changed outcomes before applying';
}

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

  // Policy Versioning, Rollback & Live Replay Diff state
  const [policyVersions, setPolicyVersions] = useState<PolicyVersionRecord[]>([]);
  const [activeVersionNum, setActiveVersionNum] = useState<number>(1);
  const [candFirewall, setCandFirewall] = useState<'balanced' | 'strict'>('strict');
  const [candTopK, setCandTopK] = useState<number>(5);
  const [candAbstain, setCandAbstain] = useState<boolean>(true);
  const [policyBusy, setPolicyBusy] = useState(false);
  const [policyFeedback, setPolicyFeedback] = useState<string | null>(null);
  const [replayBusy, setReplayBusy] = useState(false);
  const [replayProgress, setReplayProgress] = useState<string | null>(null);
  const [replayLiveRows, setReplayLiveRows] = useState<ReplayTraceComparison[]>([]);
  const [replayReport, setReplayReport] = useState<ReplayDiffReport | null>(null);
  const [replayTableOpen, setReplayTableOpen] = useState(false);

  const loadPolicyHistory = async () => {
    try {
      const [hist, curPol] = await Promise.all([
        apiJson<PolicyHistoryResponse>('/v1/mesh/policy/history', apiKey),
        apiJson<RuntimePolicy>('/v1/mesh/policy', apiKey),
      ]);
      setPolicyVersions(hist.versions ?? []);
      setActiveVersionNum(hist.active_version ?? 1);
      if (typeof curPol.rag_top_k === 'number') setCandTopK(curPol.rag_top_k);
      if (typeof curPol.abstain_on_low_support === 'boolean') {
        setCandAbstain(curPol.abstain_on_low_support);
      }
      setCandFirewall(curPol.firewall_mode === 'strict' ? 'strict' : 'balanced');
    } catch {
      // Non-fatal; keep defaults
    }
  };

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
    loadPolicyHistory();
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

  const runPolicyReplay = async () => {
    setReplayBusy(true);
    setReplayProgress('Starting live replay…');
    setReplayLiveRows([]);
    setPolicyFeedback(null);
    setError(null);
    try {
      await consumeSsePost(
        '/v1/mesh/replay/diff/stream',
        apiKey,
        {
          firewall_mode: candFirewall,
          rag_top_k: candTopK,
          abstain_on_low_support: candAbstain,
          max_traces: 12,
        },
        (ev: SseEvent) => {
          if (ev.event === 'replay_started') {
            const total = Number(ev.data.total_traces ?? 0);
            setReplayProgress(`Replaying 0 of ${total} past questions…`);
          } else if (ev.event === 'trace_replayed') {
            const doneCount = Number(ev.data.completed ?? 0);
            const total = Number(ev.data.total_traces ?? 0);
            setReplayProgress(`Replaying ${doneCount} of ${total} past questions…`);
            setReplayLiveRows((prev) => [...prev, ev.data as unknown as ReplayTraceComparison]);
          } else if (ev.event === 'done') {
            setReplayReport(ev.data as unknown as ReplayDiffReport);
            setReplayProgress(null);
            setReplayTableOpen(true);
          }
        }
      );
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setReplayBusy(false);
    }
  };

  const applyCandidatePolicy = async () => {
    setPolicyBusy(true);
    setPolicyFeedback(null);
    setError(null);
    try {
      const res = await apiJson<RuntimePolicy & { version?: PolicyVersionRecord }>(
        '/v1/mesh/policy',
        apiKey,
        {
          method: 'POST',
          body: JSON.stringify({
            firewall_mode: candFirewall,
            rag_top_k: candTopK,
            abstain_on_low_support: candAbstain,
            author: 'desk-operator',
            rationale: `Updated rule: firewall=${candFirewall}, top_k=${candTopK}, hold_low_evidence=${candAbstain}`,
          }),
        }
      );
      const verNum = res.version?.version_num;
      setPolicyFeedback(
        verNum
          ? `Applied Rule v${verNum} (${candFirewall} guard, ${candTopK} matches, ${candAbstain ? 'hold low evidence' : 'allow draft'}).`
          : 'Applied new rule.'
      );
      await loadPolicyHistory();
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPolicyBusy(false);
    }
  };

  const restorePolicyVersion = async (versionNum: number) => {
    setPolicyBusy(true);
    setPolicyFeedback(null);
    setError(null);
    try {
      const res = await apiJson<RuntimePolicy & { version?: PolicyVersionRecord }>(
        '/v1/mesh/policy/rollback',
        apiKey,
        {
          method: 'POST',
          body: JSON.stringify({
            version_num: versionNum,
            author: 'desk-operator',
            rationale: `Restored Rule v${versionNum} from Step 4 history`,
          }),
        }
      );
      const newVer = res.version?.version_num;
      setPolicyFeedback(
        newVer
          ? `Restored Rule v${versionNum} as new active Rule v${newVer} (full history preserved).`
          : `Restored Rule v${versionNum}.`
      );
      await loadPolicyHistory();
      onRefreshOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPolicyBusy(false);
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

      {/* Editorial Double-Hairline Divider -> Policy Versioning, Rollback & Live Replay Diff */}
      <hr className="editorial-divider" />

      <div className="plate" data-testid="policy-replay-section">
        <div className="plate__head">
          <div>
            <p className="hero-kicker" style={{ marginBottom: 4 }}>
              {techMode
                ? 'IMMUTABLE POLICY REGISTRY · 1-CLICK ROLLBACK · LIVE TRACE REPLAY DIFF'
                : 'BEFORE YOU CHANGE A RULE: REPLAY PAST TRAFFIC'}
            </p>
            <h2 className="plate__title">
              {techMode
                ? 'Policy version registry & non-destructive trace replay diff'
                : 'Test a rule change on past questions before turning it on'}
            </h2>
            <p className="plate__sub">
              Every rule change is saved as an immutable version. Replay past questions side-by-side without changing the live rule, or restore any prior version in one click.
            </p>
          </div>
          <span className="status-chip state-verified" data-testid="active-policy-version-badge">
            ● Rule v{activeVersionNum} · active
          </span>
        </div>

        {/* Policy Version History Strip */}
        <div className="policy-history-strip" data-testid="policy-history-strip">
          {policyVersions.slice(0, 4).map((ver) => (
            <div
              key={`${ver.tenant_id}-v${ver.version_num}`}
              className={`policy-version-card ${ver.is_active ? 'state-verified' : 'state-waiting'}`}
            >
              <div>
                <div className="policy-version-card__head">
                  <strong>
                    Rule v{ver.version_num}
                    {ver.is_active ? ' · active' : ''}
                  </strong>
                  <span className="status-chip state-verified">
                    {techMode
                      ? `${ver.policy.firewall_mode} · k=${ver.policy.rag_top_k}`
                      : ver.policy.firewall_mode === 'strict'
                      ? 'Strict guard'
                      : 'Balanced guard'}
                  </span>
                </div>
                <p className="policy-version-card__meta" style={{ marginTop: 6 }}>
                  {ver.rationale}
                </p>
                {techMode && (
                  <p
                    className="policy-version-card__meta"
                    style={{ fontFamily: 'var(--font-mono)', marginTop: 4 }}
                  >
                    sha256: {ver.policy_sha256.slice(0, 12)}… · by {ver.author}
                  </p>
                )}
              </div>
              {!ver.is_active && (
                <button
                  type="button"
                  className="btn-ink"
                  data-testid={`restore-policy-v${ver.version_num}`}
                  disabled={policyBusy}
                  onClick={() => restorePolicyVersion(ver.version_num)}
                >
                  Restore this version
                </button>
              )}
            </div>
          ))}
        </div>

        {/* Candidate Rule Controls */}
        <div className="policy-controls-grid">
          <div className="field-group" style={{ marginBottom: 0 }}>
            <label htmlFor="cand-firewall-mode">
              {techMode ? 'firewall_mode' : 'Firewall strictness'}
            </label>
            <div style={{ display: 'flex', gap: 8 }}>
              <button
                type="button"
                id="cand-firewall-mode"
                className={`btn-ink ${candFirewall === 'balanced' ? 'is-selected' : ''}`}
                style={{ flex: 1 }}
                aria-pressed={candFirewall === 'balanced'}
                onClick={() => setCandFirewall('balanced')}
              >
                {techMode ? 'balanced' : 'Balanced'}
              </button>
              <button
                type="button"
                className={`btn-ink ${candFirewall === 'strict' ? 'is-selected' : ''}`}
                style={{ flex: 1 }}
                aria-pressed={candFirewall === 'strict'}
                onClick={() => setCandFirewall('strict')}
              >
                {techMode ? 'strict' : 'Strict'}
              </button>
            </div>
          </div>

          <div className="field-group" style={{ marginBottom: 0 }}>
            <label htmlFor="cand-top-k">
              {techMode ? 'rag_top_k (source matches)' : 'Minimum source matches'}
            </label>
            <select
              id="cand-top-k"
              className="field-input"
              value={candTopK}
              onChange={(e) => setCandTopK(Number(e.target.value))}
            >
              <option value={2}>2 source passages</option>
              <option value={3}>3 source passages</option>
              <option value={5}>5 source passages (default)</option>
              <option value={8}>8 source passages</option>
            </select>
          </div>

          <div className="field-group" style={{ marginBottom: 0 }}>
            <label htmlFor="cand-abstain-toggle">
              {techMode ? 'abstain_on_low_support' : 'Low-evidence answers'}
            </label>
            <button
              type="button"
              id="cand-abstain-toggle"
              className={`btn-ink ${candAbstain ? 'is-selected' : ''}`}
              style={{ width: '100%' }}
              aria-pressed={candAbstain}
              onClick={() => setCandAbstain((v) => !v)}
            >
              {candAbstain
                ? techMode
                  ? 'Abstain: ON (hold low support)'
                  : 'Hold low-evidence answers: ON'
                : techMode
                ? 'Abstain: OFF (emit draft)'
                : 'Hold low-evidence answers: OFF'}
            </button>
          </div>
        </div>

        <div className="hero-actions">
          <button
            type="button"
            className="btn-ink is-selected"
            data-testid="replay-diff-btn"
            disabled={replayBusy}
            onClick={runPolicyReplay}
          >
            {replayBusy
              ? replayProgress ?? 'Replaying…'
              : techMode
              ? 'Run Live Replay Diff (SSE)'
              : 'Replay past questions'}
          </button>
          <button
            type="button"
            className="btn-ink"
            data-testid="apply-policy-btn"
            disabled={policyBusy}
            onClick={applyCandidatePolicy}
          >
            {policyBusy
              ? 'Saving rule…'
              : techMode
              ? 'Promote Candidate Policy'
              : 'Apply new rule'}
          </button>
        </div>

        {policyFeedback && (
          <div
            className="plate state-verified"
            style={{ marginTop: 12 }}
            data-testid="policy-feedback"
          >
            {policyFeedback}
          </div>
        )}

        {/* Impact Summary & Expandable Before/After Table */}
        {replayReport ? (
          <div data-testid="replay-diff-summary">
            <div className="replay-impact-bar state-verified">
              <div style={{ fontSize: 15, fontWeight: 600 }}>
                {replayReport.summary.total_replayed} replayed ·{' '}
                {replayReport.summary.unchanged_count} unchanged ·{' '}
                {replayReport.summary.flipped_count} outcomes changed
              </div>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
                <span className="status-chip state-waiting">
                  {techMode
                    ? replayReport.trace_source
                    : replayReport.trace_source === 'stored_tenant_traces'
                    ? 'Past desk questions'
                    : 'Canonical sample set'}
                </span>
                <span
                  className={`status-chip ${
                    replayReport.summary.recommendation === 'SAFE_TO_PROMOTE'
                      ? 'state-verified'
                      : replayReport.summary.recommendation === 'HIGH_IMPACT_BLOCK'
                      ? 'state-conflict'
                      : 'state-waiting'
                  }`}
                >
                  {formatRecommendation(replayReport.summary.recommendation, techMode)}
                </span>
              </div>
            </div>

            <div className="hero-actions" style={{ marginTop: 12 }}>
              <button
                type="button"
                className="btn-ink"
                data-testid="toggle-replay-table-btn"
                aria-expanded={replayTableOpen}
                onClick={() => setReplayTableOpen((o) => !o)}
              >
                {replayTableOpen
                  ? 'Hide per-question comparison'
                  : `Show per-question comparison (${replayReport.traces.length})`}
              </button>
              {techMode && (
                <span
                  style={{
                    fontFamily: 'var(--font-mono)',
                    fontSize: 14,
                    color: 'var(--muted)',
                  }}
                >
                  report_sha256: {replayReport.report_sha256.slice(0, 16)}…
                </span>
              )}
            </div>

            {replayTableOpen && (
              <div className="replay-table-wrap">
                <table className="replay-table">
                  <thead>
                    <tr>
                      <th>Question</th>
                      <th>Before (Rule v{replayReport.baseline_version})</th>
                      <th>After (Candidate)</th>
                      <th>Change</th>
                      <th>Latency Δ</th>
                    </tr>
                  </thead>
                  <tbody>
                    {replayReport.traces.map((row) => (
                      <tr
                        key={`${replayReport.replay_id}-${row.index}`}
                        className={row.flipped ? 'is-flipped' : ''}
                      >
                        <td>{row.label}</td>
                        <td>{formatOutcome(row.baseline_outcome, techMode)}</td>
                        <td>{formatOutcome(row.candidate_outcome, techMode)}</td>
                        <td>
                          {row.flipped
                            ? techMode
                              ? row.flip_direction
                              : 'Changed'
                            : 'Unchanged'}
                        </td>
                        <td style={{ fontFamily: 'var(--font-mono)', whiteSpace: 'nowrap' }}>
                          {row.latency_delta_ms >= 0 ? '+' : ''}
                          {row.latency_delta_ms.toFixed(1)} ms
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ) : replayLiveRows.length > 0 ? (
          <div className="plate state-waiting" style={{ marginTop: 14 }}>
            <strong>{replayProgress ?? 'Replaying past questions…'}</strong>
            <p style={{ margin: '4px 0 0', fontSize: 14, color: 'var(--muted)' }}>
              Completed {replayLiveRows.length} comparisons so far.
            </p>
          </div>
        ) : (
          <div className="plate state-unrun" style={{ marginTop: 14 }}>
            <strong>No replay run yet</strong>
            <p style={{ margin: '4px 0 0', fontSize: 14, color: 'var(--muted)' }}>
              Pick a candidate rule above and click &ldquo;Replay past questions&rdquo; to see exactly which answers would change before applying.
            </p>
          </div>
        )}

        <div className="boundary-box" style={{ marginTop: 14 }}>
          <h3 className="boundary-box__title">What this does not show</h3>
          <ul>
            {(
              replayReport?.what_this_does_not_show ?? [
                'Replaying past traffic measures impact on previously seen prompts; it cannot predict novel zero-day phrasing or future topic drift.',
                'When fewer than 3 stored tenant traces exist, replay uses a 6-prompt canonical sample set rather than production volume.',
              ]
            ).map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        </div>
      </div>
    </section>
  );
};
