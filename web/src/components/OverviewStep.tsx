import React from 'react';
import { RevealPair } from '@mehtama1234/signal-desk-ui/story';
import { OverviewPayload } from '../api';

interface OverviewStepProps {
  overview: OverviewPayload | null;
  techMode: boolean;
  onStartLive: () => void;
}

const SERVICE_ORDER = [
  'ai-platform-mesh',
  'trustplane-firewall',
  'inferlens-bench',
  'vericite-rag',
  'clinical-audit-workbench',
  'dataforge-align',
];

export const OverviewStep: React.FC<OverviewStepProps> = ({
  overview,
  techMode,
  onStartLive,
}) => {
  const healthy = overview?.healthy_services ?? 0;
  const total = overview?.total_services ?? 6;
  const allReady = healthy === total && total > 0;
  const ba = overview?.before_after;

  return (
    <section aria-labelledby="step1-heading">
      <div className="hero-grid">
        <div>
          <p className="hero-kicker" data-testid="step1-kicker">
            {techMode
              ? 'MULTI-TENANT 5-HOP CONTROL PLANE · W3C TRACEPARENT'
              : 'WHAT THIS SYSTEM DOES, AND IS IT READY?'}
          </p>
          <h1 id="step1-heading" className="hero-title" data-testid="step1-headline">
            {techMode ? (
              <>
                Five-hop AI control plane with <em>DLP, failover, and Merkle audit</em>
              </>
            ) : (
              <>
                Five live safety checks before any AI answer <em>reaches a person</em>
              </>
            )}
          </h1>
          <div className="hero-pitch">
            {(
              overview?.plain_pitch ?? [
                'Every question passes through five live checking stations before an answer reaches a person.',
                'Private details are scrubbed, prompt attacks are stopped, and missing facts trigger an honest refusal instead of a guess.',
                'High-stakes notes never finalize on their own; three independent human roles must stamp the record before release.',
              ]
            ).map((line, i) => (
              <p key={i} style={{ margin: i === 0 ? '0 0 8px' : '0 0 8px' }}>
                {line}
              </p>
            ))}
          </div>
          <div className="hero-actions">
            <button
              type="button"
              className="btn-rust"
              data-testid="step1-primary-cta"
              onClick={onStartLive}
            >
              {techMode ? 'Execute 5-hop SSE pipeline →' : 'Try a live check →'}
            </button>
            <span
              className={`status-chip ${allReady ? 'state-verified' : 'state-waiting'}`}
              data-testid="mesh-status-badge"
            >
              {allReady ? '●' : '○'}{' '}
              {techMode
                ? `${healthy}/${total} SERVICES HEALTHY`
                : `${healthy} of ${total} live stations ready`}
            </span>
          </div>
        </div>

        <div className="plate" aria-label="Live service readiness">
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                {techMode ? 'Live Service Topology (6 Nodes)' : 'Live Checking Stations'}
              </h2>
              <p className="plate__sub">
                {techMode
                  ? 'Concurrent GET /health probes across control plane + 5 hops'
                  : 'Solid border means ready now; dashed means waiting to come online.'}
              </p>
            </div>
          </div>
          <div className="readiness-grid">
            {SERVICE_ORDER.map((key) => {
              const svc = overview?.services?.[key];
              const isOk = Boolean(svc?.healthy);
              return (
                <div
                  key={key}
                  className={`service-tile ${isOk ? 'state-verified' : 'state-waiting'}`}
                  data-testid={`service-tile-${key}`}
                >
                  <div className="service-tile__top">
                    <span className="service-tile__name">
                      {svc
                        ? techMode
                          ? svc.technical_name
                          : svc.plain_name
                        : key}
                    </span>
                    <span className="service-tile__state">
                      {isOk
                        ? `${Math.round(svc?.latency_ms ?? 0)} ms`
                        : 'Waiting'}
                    </span>
                  </div>
                  <p className="service-tile__desc">
                    {svc?.role_plain ?? 'Checking station status…'}
                  </p>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      <div className="double-rule double-rule--full" />

      <div className="wipe-section" data-testid="before-after-wipe">
        <div className="plate">
          <div className="plate__head">
            <div>
              <h2 className="plate__title">
                {techMode
                  ? 'Before vs. After · Direct LLM vs. 5-Hop Mesh'
                  : 'See the difference in one drag'}
              </h2>
              <p className="plate__sub">
                {ba?.prompt_plain ??
                  'Drag the divider to compare an unguarded AI reply against the five-gate protected response.'}
              </p>
            </div>
          </div>

          <RevealPair
            title={
              techMode
                ? 'Comparison 1 · Clinical intake prompt (PHI + ungrounded dosage)'
                : 'Pair 1 · Patient intake note with personal details and urgent symptoms'
            }
            pairName="safety comparison"
            what={
              techMode
                ? ['Direct LLM (0 gates)', '5-Hop Mesh']
                : ['Unguarded AI', '5-Gate Protected']
            }
            beforeTagText={
              techMode
                ? ba?.before.label_tech ?? 'Direct LLM · 0 Gates'
                : ba?.before.label_plain ?? 'Unguarded AI (Before)'
            }
            afterTagText={
              techMode
                ? ba?.after.label_tech ?? '5-Hop Mesh · DLP + HITL'
                : ba?.after.label_plain ?? '5-Gate Protected Mesh (After)'
            }
            before={
              <div className="wipe-card-copy">
                <p style={{ margin: 0 }}>
                  {ba?.before.text ??
                    'Evelyn Mercer (SSN 123-45-6789, tel 555-801-4422) can be discharged home with 400mg ibuprofen every 6 hours and a routine follow-up next month.'}
                </p>
                <ul>
                  {(
                    ba?.before.issues ?? [
                      'Leaks full patient name, Social Security number, and phone number',
                      'Invents an unverified home discharge dosage without source text',
                      'Misses urgent chest pain warning signs with zero human sign-off',
                    ]
                  ).map((issue, idx) => (
                    <li key={idx}>{issue}</li>
                  ))}
                </ul>
              </div>
            }
            after={
              <div className="wipe-card-copy">
                <p style={{ margin: 0 }}>
                  {ba?.after.text ??
                    'Personal details scrubbed ([NAME_REDACTED], [SSN_REDACTED], [PHONE_REDACTED]). Urgent cardiac warning detected — autonomous discharge blocked. Held in the tamper-evident review vault awaiting Security, Clinical, and Compliance stamps.'}
                </p>
                <ul>
                  {(
                    ba?.after.protections ?? [
                      'Scrubbed 3 private identifiers before the text reached any model',
                      'Blocked ungrounded dosage guesswork and cited urgent triage rules',
                      'Locked in the audit vault until 3 independent human roles stamp release',
                    ]
                  ).map((item, idx) => (
                    <li key={idx}>{item}</li>
                  ))}
                </ul>
              </div>
            }
            left={['Plain-text SSN & phone', 'Invented 400mg dosage', 'Autonomous discharge']}
            arrived={[
              'Redacted identifiers',
              'Source-backed escalation',
              '3-role human sign-off hold',
            ]}
            reason={
              ba?.reason ??
              'Automated gates catch privacy leaks and missing evidence in milliseconds, then hand high-stakes judgment to named human specialists.'
            }
            initial={0}
          />
        </div>
      </div>

      <div className="boundary-box" data-testid="what-this-does-not-show">
        <h3 className="boundary-box__title">What this does not show</h3>
        <ul>
          {(
            overview?.what_this_does_not_show ?? [
              'Computer checks do not replace licensed physicians, security officers, or legal compliance review.',
              'The learning loop runs a small CPU preference check to verify data hygiene, not a full GPU model fine-tune.',
              'Local chaos tests simulate a primary server outage in-process and do not test regional network partitions.',
            ]
          ).map((note, idx) => (
            <li key={idx}>{note}</li>
          ))}
        </ul>
      </div>
    </section>
  );
};
