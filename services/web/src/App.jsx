// src/App.jsx - the shell: sidebar (pages) | page content | copilot chat (always on the right)
//
// Shared state lives here so the period filter scopes every page:
//   status  - get_plant_status (each machine's state now, and the data's "now": as_of)
//   risk    - rank_machine_risk (health verdict per machine: shown in the sidebar and on every page)
//   plant   - site, machines, time zone, interval (describe_data, loaded first: nothing is hard-coded)
//   period  - Last day / Last 7 days / Last 28 days

import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { BrowserRouter, Navigate, NavLink, Route, Routes } from 'react-router-dom';
import { tool } from './api.js';
import ChatPanel from './components/ChatPanel.jsx';
import { HEALTH, Icon } from './components/ui.jsx';
import { loadPlant, machines, PERIODS, site } from './plant.js';
import Overview from './pages/Overview.jsx';
import Machines from './pages/Machines.jsx';
import Alerts from './pages/Alerts.jsx';
import DataQuality from './pages/DataQuality.jsx';

const PlantContext = createContext(null);

export function usePlant() {
  return useContext(PlantContext);
}

const REFRESH_MS = 60000;            // status refresh: the meters send every 40 s

export default function App() {
  const [status, setStatus] = useState(null);
  const [risk, setRisk] = useState(null);
  const [plantReady, setPlantReady] = useState(false);
  // Start period from the link (?period=day|week|month), so a view can be shared; default 7 days
  const [periodId, setPeriodId] = useState(() => {
    const asked = new URLSearchParams(window.location.search).get('period');
    return PERIODS.some(p => p.id === asked) ? asked : 'week';
  });
  const [error, setError] = useState(null);
  const [checkedAt, setCheckedAt] = useState(null);      // when this screen last fetched (browser clock)

  const refresh = useCallback(() => {
    Promise.all([tool('get_plant_status', {}), tool('rank_machine_risk', {})])
      .then(([statusData, riskData]) => {
        setStatus(statusData);
        setRisk(riskData);
        setError(null);
        setCheckedAt(new Date());
      })
      .catch(setError);
  }, []);

  useEffect(() => {
    // Plant facts first (machines, site, time zone); the pages need them to draw anything
    loadPlant()
      .then(() => {
        setPlantReady(true);
        refresh();
      })
      .catch(setError);
    const timer = setInterval(refresh, REFRESH_MS);
    return () => clearInterval(timer);
  }, [refresh]);

  // Health of one machine ('good' | 'warning' | 'critical'), null until loaded
  const healthOf = id => {
    const row = risk ? risk.ranking.find(r => r.machine === id) : null;
    return row ? row.health : null;
  };
  const value = { status, risk, healthOf, periodId, setPeriodId, asOf: status ? status.as_of : null };

  return (
    <PlantContext.Provider value={value}>
      <BrowserRouter>
        <div className="shell">
          <aside className="sidebar">
            <div className="brand">
              <div className="brand-name">Plant Copilot</div>
              <div className="brand-sub">{plantReady ? site().name : ''}</div>
            </div>
            <nav className="nav" aria-label="Pages">
              <div className="nav-section">Plant</div>
              <NavLink to="/" end className="nav-item"><Icon name="overview" />Overview</NavLink>
              <NavLink to="/alerts" className="nav-item"><Icon name="alert" />Alerts</NavLink>
              <div className="nav-section">Machines</div>
              {plantReady && machines().map(m => {
                const health = HEALTH[healthOf(m.id)];
                return (
                  <NavLink key={m.id} to={'/machines/' + m.id} className="nav-item nav-machine"
                    title={health ? m.name + ': ' + health.word : m.name}>
                    <span className="swatch" style={{ background: m.color }} />
                    <span className="nav-machine-name">{m.name}</span>
                    {health && <span className={'health-dot ' + health.cls} aria-label={health.word} />}
                  </NavLink>
                );
              })}
              <div className="nav-section">Trust</div>
              <NavLink to="/data" className="nav-item"><Icon name="quality" />Data quality</NavLink>
            </nav>
            <div className="sidebar-foot">
              {status ? <>Data up to<br /><strong>{status.as_of}</strong> (plant time)</> : 'Connecting...'}
              {checkedAt && <div className="muted">Checked {checkedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}, every minute</div>}
              {error && status && <div className="stale" role="status">Refresh failed: showing older data, retrying</div>}
            </div>
          </aside>

          <main className="content">
            {error && !status && (
              <div className="error-box" role="alert">{error.message}</div>
            )}
            {plantReady && (
              <Routes>
                <Route path="/" element={<Overview />} />
                <Route path="/machines" element={<Machines />} />
                <Route path="/machines/:id" element={<Machines />} />
                <Route path="/alerts" element={<Alerts />} />
                <Route path="/data" element={<DataQuality />} />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Routes>
            )}
          </main>

          {plantReady && <ChatPanel />}
        </div>
      </BrowserRouter>
    </PlantContext.Provider>
  );
}
