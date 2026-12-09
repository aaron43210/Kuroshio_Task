// src/App.jsx - the shell: top bar (pages, data freshness) | page content | copilot chat (on the right)
//
// Shared state lives here so the period filter scopes every page:
//   status  - get_plant_status (each machine's state now, and the data's "now": as_of)
//   risk    - rank_machine_risk (health verdict per machine: shown in the sidebar and on every page)
//   plant   - site, machines, time zone, interval (describe_data, loaded first: nothing is hard-coded)
//   period  - Last day / Last 7 days / Last 28 days

import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { BrowserRouter, Navigate, NavLink, Route, Routes } from 'react-router-dom';
import { tool } from './api.js';
import ChatPanel from './components/ChatPanel.jsx';
import { loadPlant, PERIODS, site } from './plant.js';
import Overview from './pages/Overview.jsx';
import Machines from './pages/Machines.jsx';
import Alerts from './pages/Alerts.jsx';
import DataQuality from './pages/DataQuality.jsx';

const PlantContext = createContext(null);

export function usePlant() {
  return useContext(PlantContext);
}

const REFRESH_MS = 10000;            // live view: a saved batch shows within 10 s (status is never cached; < 1 ms)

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

  const riskAsOf = useRef(null);          // health only changes when a new batch is saved
  const refresh = useCallback(() => {
    tool('get_plant_status', {})
      .then(async statusData => {
        if (riskAsOf.current !== statusData.as_of) {
          setRisk(await tool('rank_machine_risk', {}));
          riskAsOf.current = statusData.as_of;
        }
        setStatus(statusData);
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
          <header className="topbar">
            <div className="brand">
              <span className="brand-mark" aria-hidden="true" />
              <div>
                <div className="brand-name">Plant Copilot</div>
                <div className="brand-sub">{plantReady ? site().name : ''}</div>
              </div>
            </div>
            <nav className="nav" aria-label="Pages">
              <NavLink to="/" end className="nav-item">Home</NavLink>
              <NavLink to="/machines" className="nav-item">Machines</NavLink>
              <NavLink to="/alerts" className="nav-item">Alerts</NavLink>
            </nav>
            <div className="fresh" role="status">
              {status ? <>Live data up to <strong>{status.as_of.slice(11, 16)}</strong></> : 'Connecting...'}
              {checkedAt && <span className="muted"> · checked {checkedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>}
              {error && status && <div className="stale">Could not refresh: showing older data, retrying</div>}
            </div>
          </header>

          <div className="body">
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
        </div>
      </BrowserRouter>
    </PlantContext.Provider>
  );
}
