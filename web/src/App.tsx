import React, { useCallback, useEffect, useState } from 'react';
import { apiJson, MeshHealth, TENANTS, TenantOption } from './api';
import { ChaosWorkspace } from './components/ChaosWorkspace';
import { ExecuteWorkspace } from './components/ExecuteWorkspace';
import { FlywheelWorkspace } from './components/FlywheelWorkspace';
import { HitlWorkspace } from './components/HitlWorkspace';

type TabId = 'execute' | 'chaos' | 'hitl' | 'flywheel';
type ThemeId = 'research-light' | 'research-dark';

const TABS: Array<{ id: TabId; label: string }> = [
  { id: 'execute', label: 'Live Execution' },
  { id: 'chaos', label: 'Chaos & Failover' },
  { id: 'hitl', label: 'Clinician HITL & Audit Vault' },
  { id: 'flywheel', label: 'DPO Flywheel & Traces' },
];

const SERVICE_ORDER = [
  { key: 'trustplane-firewall', label: 'TrustPlane' },
  { key: 'inferlens-bench', label: 'InferLens' },
  { key: 'vericite-rag', label: 'VeriCite' },
  { key: 'clinical-audit-workbench', label: 'Clinical Audit' },
  { key: 'dataforge-align', label: 'DataForge' },
];

function parseHashTab(): TabId {
  const h = window.location.hash.replace(/^#/, '');
  if (h === 'execute' || h === 'chaos' || h === 'hitl' || h === 'flywheel') {
    return h;
  }
  return 'execute';
}

export const App: React.FC = () => {
  const [tab, setTab] = useState<TabId>(parseHashTab);
  const [theme, setTheme] = useState<ThemeId>('research-light');
  const [tenant, setTenant] = useState<TenantOption>(TENANTS[0]);
  const [health, setHealth] = useState<MeshHealth | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
  }, [theme]);

  useEffect(() => {
    const onHash = () => setTab(parseHashTab());
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  const selectTab = (next: TabId) => {
    setTab(next);
    window.location.hash = `#${next}`;
  };

  const refreshHealth = useCallback(async () => {
    try {
      const h = await apiJson<MeshHealth>('/v1/mesh/health', '');
      setHealth(h);
    } catch {
      // ignore transient poll error
    }
  }, []);

  useEffect(() => {
    void refreshHealth();
    const timer = window.setInterval(() => {
      void refreshHealth();
    }, 8000);
    return () => window.clearInterval(timer);
  }, [refreshHealth]);

  const allHealthy = health?.status === 'ok';

  return (
    <div className="studio-shell">
      <header className="masthead">
        <div className="masthead-top">
          <div className="brand-block">
            <span
              className={`brand-mark ${health && !allHealthy ? 'degraded' : ''}`}
              aria-hidden="true"
            />
            <div>
              <h1 className="brand-title">AI Platform Mesh</h1>
              <div className="brand-sub">Signal Desk Command Studio · 5-Hop Control Plane</div>
            </div>
          </div>

          <div className="controls-bar">
            <label htmlFor="tenant-select" className="section-kicker">
              Tenant
            </label>
            <select
              id="tenant-select"
              data-testid="tenant-select"
              style={{ width: 'auto', minWidth: 165 }}
              value={tenant.id}
              onChange={(e) => {
                const found = TENANTS.find((t) => t.id === e.target.value);
                if (found) setTenant(found);
              }}
            >
              {TENANTS.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.id} ({t.tier})
                </option>
              ))}
            </select>

            <button
              type="button"
              className="btn"
              data-testid="theme-toggle-btn"
              onClick={() =>
                setTheme((prev) =>
                  prev === 'research-light' ? 'research-dark' : 'research-light'
                )
              }
            >
              {theme === 'research-light' ? 'Dark Slate' : 'Light Alabaster'}
            </button>

            <a
              href="/metrics"
              className="badge"
              style={{ textDecoration: 'none' }}
              target="_blank"
              rel="noreferrer"
            >
              /metrics
            </a>
          </div>
        </div>

        <div className="health-strip" data-testid="health-strip">
          <div className="service-pills">
            <span className="svc-pill">
              <span className="svc-dot" />
              Mesh Control Plane
            </span>
            {SERVICE_ORDER.map((svc) => {
              const info = health?.services?.[svc.key];
              const ok = Boolean(info?.healthy);
              return (
                <span key={svc.key} className="svc-pill">
                  <span className={`svc-dot ${info && !ok ? 'down' : ''}`} />
                  {svc.label}
                  {info ? ` · ${info.latency_ms.toFixed(0)}ms` : ''}
                </span>
              );
            })}
          </div>
          <span className={`badge ${allHealthy ? 'ok' : 'warn'}`} data-testid="mesh-status-badge">
            {health
              ? `${health.status.toUpperCase()} (${health.healthy_services + 1}/${health.total_services + 1} SERVICES)`
              : 'PROBING MESH...'}
          </span>
        </div>

        <nav className="nav-tabs" aria-label="Studio Workspaces">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`nav-tab ${tab === t.id ? 'active' : ''}`}
              data-testid={`tab-${t.id}`}
              onClick={() => selectTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
      </header>

      <main className="studio-main">
        {tab === 'execute' && (
          <ExecuteWorkspace apiKey={tenant.apiKey} onComplete={() => void refreshHealth()} />
        )}
        {tab === 'chaos' && (
          <ChaosWorkspace apiKey={tenant.apiKey} onUpdated={() => void refreshHealth()} />
        )}
        {tab === 'hitl' && (
          <HitlWorkspace apiKey={tenant.apiKey} onUpdated={() => void refreshHealth()} />
        )}
        {tab === 'flywheel' && (
          <FlywheelWorkspace apiKey={tenant.apiKey} onUpdated={() => void refreshHealth()} />
        )}
      </main>
    </div>
  );
};
