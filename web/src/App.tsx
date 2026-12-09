import React, { useCallback, useEffect, useState } from 'react';
import { apiJson, OverviewPayload, TENANTS } from './api';
import { OverviewStep } from './components/OverviewStep';
import { TryLiveStep } from './components/TryLiveStep';
import { StressTestStep } from './components/StressTestStep';
import { SignOffStep } from './components/SignOffStep';

type StepId = 1 | 2 | 3 | 4;

const STEPS: Array<{ id: StepId; label: string; short: string; question: string }> = [
  { id: 1, label: '1. Overview', short: '1. Overview', question: 'What does this system do, and is it ready?' },
  { id: 2, label: '2. Try Live', short: '2. Try Live', question: 'Watch every check happen in real time' },
  { id: 3, label: '3. Stress Test', short: '3. Stress Test', question: 'Prove it holds up under attack & outage' },
  { id: 4, label: '4. Sign-Off', short: '4. Sign-Off', question: 'Who still needs to sign off, and how does it improve?' },
];

export const App: React.FC = () => {
  const [step, setStep] = useState<StepId>(1);
  const [theme, setTheme] = useState<'research-light' | 'research-dark'>('research-light');
  const [techMode, setTechMode] = useState<boolean>(false);
  const [tenantId, setTenantId] = useState<string>(TENANTS[0].id);
  const [overview, setOverview] = useState<OverviewPayload | null>(null);

  const activeTenant = TENANTS.find((t) => t.id === tenantId) ?? TENANTS[0];

  const fetchOverview = useCallback(async () => {
    try {
      const data = await apiJson<OverviewPayload>('/v1/mesh/overview', '');
      setOverview(data);
    } catch {
      // Keep previous overview snapshot if a background poll blips
    }
  }, []);

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
  }, [theme]);

  useEffect(() => {
    fetchOverview();
  }, [fetchOverview]);

  // Keyboard shortcuts 1-4 to switch steps when not typing in an input
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName ?? '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (e.key === '1') setStep(1);
      else if (e.key === '2') setStep(2);
      else if (e.key === '3') setStep(3);
      else if (e.key === '4') setStep(4);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const currentStepMeta = STEPS.find((s) => s.id === step) ?? STEPS[0];

  return (
    <div>
      {/* Slim single-line top bar (<= 48px on desktop, zero wrapped links) */}
      <header className="topbar" data-testid="topbar">
        <div className="topbar__brand">
          <span className="topbar__mark" aria-hidden="true" />
          <span>AI Platform Mesh</span>
        </div>

        <nav className="topbar__nav" aria-label="Primary steps">
          {STEPS.map((s) => (
            <button
              key={s.id}
              type="button"
              className={`topbar__step ${step === s.id ? 'is-active' : ''}`}
              data-testid={`step-nav-${s.id}`}
              aria-current={step === s.id ? 'page' : undefined}
              onClick={() => setStep(s.id)}
            >
              {s.label}
            </button>
          ))}
        </nav>

        <div className="topbar__tools">
          <button
            type="button"
            className="topbar__btn"
            data-testid="tech-mode-toggle"
            aria-pressed={techMode}
            onClick={() => setTechMode((v) => !v)}
          >
            {techMode ? 'Technical codes' : 'Plain words'}
          </button>
          <button
            type="button"
            className="topbar__btn"
            data-testid="theme-toggle-btn"
            aria-pressed={theme === 'research-dark'}
            onClick={() =>
              setTheme((t) => (t === 'research-light' ? 'research-dark' : 'research-light'))
            }
          >
            {theme === 'research-light' ? 'Dark' : 'Light'}
          </button>
        </div>
      </header>

      {/* Whisper-quiet Step N of 4 context strip */}
      <div className="context-strip">
        <div className="context-strip__left">
          <span data-testid="step-counter">Step {step} of 4</span>
          <span>·</span>
          <span>{currentStepMeta.question}</span>
        </div>
        <div className="context-strip__right">
          <label htmlFor="tenant-select" style={{ fontFamily: 'var(--font-label)', fontSize: 14, color: 'var(--muted)' }}>
            {techMode ? 'Tenant:' : 'Workspace:'}
          </label>
          <select
            id="tenant-select"
            className="context-strip__select"
            data-testid="tenant-select"
            value={tenantId}
            onChange={(e) => setTenantId(e.target.value)}
          >
            {TENANTS.map((t) => (
              <option key={t.id} value={t.id}>
                {techMode ? `${t.label} (${t.id})` : t.plainLabel}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="double-rule" />

      <main className="shell">
        {step === 1 && (
          <OverviewStep
            overview={overview}
            techMode={techMode}
            onStartLive={() => setStep(2)}
          />
        )}
        {step === 2 && (
          <TryLiveStep
            apiKey={activeTenant.apiKey}
            techMode={techMode}
            onRefreshOverview={fetchOverview}
          />
        )}
        {step === 3 && (
          <StressTestStep
            apiKey={activeTenant.apiKey}
            techMode={techMode}
            metrics={overview?.metrics ?? null}
            onRefreshOverview={fetchOverview}
          />
        )}
        {step === 4 && (
          <SignOffStep
            apiKey={activeTenant.apiKey}
            techMode={techMode}
            onRefreshOverview={fetchOverview}
          />
        )}
      </main>

      {/* Sticky mobile bottom 4-step bar */}
      <nav className="mobile-nav" aria-label="Mobile steps">
        {STEPS.map((s) => (
          <button
            key={s.id}
            type="button"
            className={`mobile-nav__btn ${step === s.id ? 'is-active' : ''}`}
            data-testid={`mobile-step-nav-${s.id}`}
            onClick={() => setStep(s.id)}
          >
            {s.short}
          </button>
        ))}
      </nav>
    </div>
  );
};
