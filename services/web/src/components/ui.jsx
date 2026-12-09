// src/components/ui.jsx - small building blocks: square icons, cards, tiles, badges, period picker

import { useState } from 'react';
import { PERIODS } from '../plant.js';

// Square line icons: straight lines and rectangles only (no curves), square line ends
const ICON_PATHS = {
  overview: <><rect x="3" y="3" width="8" height="8" /><rect x="13" y="3" width="8" height="5" /><rect x="13" y="10" width="8" height="11" /><rect x="3" y="13" width="8" height="8" /></>,
  machine: <><rect x="3" y="7" width="18" height="12" /><polyline points="7,7 7,3 17,3 17,7" /><line x1="7" y1="13" x2="17" y2="13" /></>,
  alert: <><rect x="3" y="3" width="18" height="18" /><line x1="12" y1="7" x2="12" y2="13" /><line x1="12" y1="16" x2="12" y2="17" /></>,
  quality: <><line x1="4" y1="20" x2="20" y2="20" /><rect x="5" y="12" width="3" height="8" /><rect x="10.5" y="6" width="3" height="14" /><rect x="16" y="9" width="3" height="11" /></>,
  chat: <><polyline points="3,4 21,4 21,16 10,16 5,20 5,16 3,16 3,4" /><line x1="7" y1="9" x2="17" y2="9" /><line x1="7" y1="12" x2="13" y2="12" /></>,
  send: <><polyline points="3,3 21,12 3,21 6,12 3,3" /><line x1="6" y1="12" x2="13" y2="12" /></>,
  close: <><line x1="5" y1="5" x2="19" y2="19" /><line x1="19" y1="5" x2="5" y2="19" /></>,
  open: <><polyline points="15,5 8,12 15,19" /></>,
  energy: <><polyline points="13,2 5,13 12,13 11,22 19,10 12,10 13,2" /></>,
  money: <><rect x="2" y="6" width="20" height="12" /><rect x="9" y="9" width="6" height="6" /></>,
  idle: <><rect x="4" y="4" width="6" height="16" /><rect x="14" y="4" width="6" height="16" /></>,
  leaf: <><polyline points="4,20 20,4" /><polyline points="20,4 20,14 10,14" /><polyline points="20,4 10,4 10,14" /></>,
  table: <><rect x="3" y="4" width="18" height="16" /><line x1="3" y1="9" x2="21" y2="9" /><line x1="3" y1="14" x2="21" y2="14" /><line x1="9" y1="9" x2="9" y2="20" /></>,
  chart: <><polyline points="3,3 3,21 21,21" /><polyline points="6,16 10,11 14,14 20,6" /></>,
};

export function Icon({ name, size = 16 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="square" strokeLinejoin="miter" aria-hidden="true">
      {ICON_PATHS[name]}
    </svg>
  );
}

// Card with a title, a one-line "what this shows", and an optional table view (accessibility relief)
export function Card({ title, help, table, children, actions }) {
  const [asTable, setAsTable] = useState(false);
  return (
    <section className="card">
      <div className="card-head">
        <div>
          <h2 className="card-title">{title}</h2>
          {help && <p className="card-help">{help}</p>}
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          {actions}
          {table && (
            <button type="button" className="btn" onClick={() => setAsTable(!asTable)}>
              <Icon name={asTable ? 'chart' : 'table'} size={13} /> {asTable ? 'Show chart' : 'Show as table'}
            </button>
          )}
        </div>
      </div>
      {asTable ? table : children}
    </section>
  );
}

export function StatTile({ icon, label, value, unit, hint }) {
  return (
    <div className="stat-card">
      <div className="stat-label"><Icon name={icon} size={14} />{label}</div>
      <div className="stat-val">{value}<span className="stat-unit">{unit}</span></div>
      {hint && <div className="stat-hint">{hint}</div>}
    </div>
  );
}

// Machine state in words: colour is never the only signal
const STATE = {
  running: { cls: 'good', word: 'Working' },
  idle: { cls: 'warning', word: 'Idle (on, not producing)' },
  off: { cls: 'info', word: 'Off' },
  offline: { cls: 'critical', word: 'No data from meter' },
};

export function StateBadge({ state }) {
  const s = STATE[state] || { cls: 'info', word: state || 'Unknown' };
  return <span className={'badge ' + s.cls}><span className="swatch" style={{ background: 'currentColor', width: 7, height: 7 }} />{s.word}</span>;
}

const SEVERITY = {
  critical: { cls: 'critical', word: 'Act today' },
  warning: { cls: 'warning', word: 'Check soon' },
  info: { cls: 'info', word: 'For information' },
};

export function SeverityBadge({ severity }) {
  const s = SEVERITY[severity] || SEVERITY.info;
  return <span className={'badge ' + s.cls}><Icon name="alert" size={11} />{s.word}</span>;
}

// Health verdict from rank_machine_risk (server decides the level from config, the page only names it)
export const HEALTH = {
  good: { cls: 'good', word: 'Healthy' },
  warning: { cls: 'warning', word: 'Check soon' },
  critical: { cls: 'critical', word: 'Act today' },
};

export function HealthBadge({ health }) {
  const h = HEALTH[health] || { cls: 'info', word: 'Checking...' };
  return <span className={'badge ' + h.cls}><span className="swatch" style={{ background: 'currentColor', width: 7, height: 7 }} />{h.word}</span>;
}

export function PeriodPicker({ value, onChange }) {
  return (
    <div className="seg" role="group" aria-label="Time period">
      {PERIODS.map(p => (
        <button key={p.id} type="button" className={value === p.id ? 'on' : ''} aria-pressed={value === p.id}
          onClick={() => onChange(p.id)}>{p.label}</button>
      ))}
    </div>
  );
}

export function Loading() {
  return <div className="loading-bar" role="status" aria-label="Loading" />;
}

export function ErrorBox({ error }) {
  if (!error) return null;
  return <div className="error-box" role="alert">{error.message || String(error)}</div>;
}
