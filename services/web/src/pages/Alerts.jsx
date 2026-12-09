// src/pages/Alerts.jsx - every alert in plain words, with the standard it is based on
//
// Machine problems and meter problems are kept apart: a meter problem means the numbers are
// doubtful, not that the machine is failing.

import { useState } from 'react';
import { acknowledge, tool } from '../api.js';
import { usePlant } from '../App.jsx';
import { ErrorBox, Loading, PeriodPicker, SeverityBadge } from '../components/ui.jsx';
import { machineById, PERIODS, periodWindow, windowArgs } from '../plant.js';
import useData from '../useData.js';

// Plain names for the alert rules
const RULE_NAMES = {
  voltage_unbalance: 'Voltage unbalance',
  current_unbalance: 'Current unbalance',
  long_idle: 'Long idle time',
  meter_offline: 'Meter stopped sending',
  meter_gappy: 'Meter sending with gaps',
  duplicate_flood: 'Meter sending copies',
  reject_rate_high: 'Many bad readings',
  stuck_sensor: 'Meter frozen (same value repeated)',
  power_mismatch: 'Meter numbers do not add up',
  clock_drift: 'Meter clock is wrong',
};

const KINDS = [
  { id: 'all', label: 'All' },
  { id: 'electrical', label: 'Machine problems' },
  { id: 'sensor', label: 'Meter problems' },
];

export default function Alerts() {
  const { asOf, periodId, setPeriodId } = usePlant();
  const [kind, setKind] = useState('all');
  const [openOnly, setOpenOnly] = useState(false);
  const [withIdle, setWithIdle] = useState(false);
  const [acks, setAcks] = useState({});              // acknowledgements made on this page: alert id -> ack
  const period = PERIODS.find(p => p.id === periodId);

  const { data, error, loading } = useData(() => {
    if (!asOf) return new Promise(() => {});
    const args = { ...windowArgs(periodWindow(asOf, period)), include_idle: withIdle };
    if (kind !== 'all') args.kind = kind;
    if (openOnly) args.open_only = true;
    return tool('get_alerts', args);
  }, [asOf, periodId, kind, openOnly, withIdle]);

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">Alerts</h1>
          <p className="page-sub">Something went past a limit from an electrical standard, or a meter misbehaved.
            "Act today" alerts come first. Each one says what happened, the likely cause and what to check.</p>
        </div>
        <div className="filters">
          <div className="seg" role="group" aria-label="Alert type">
            {KINDS.map(k => (
              <button key={k.id} type="button" className={kind === k.id ? 'on' : ''} aria-pressed={kind === k.id}
                onClick={() => setKind(k.id)}>{k.label}</button>
            ))}
          </div>
          <div className="seg">
            <button type="button" className={openOnly ? 'on' : ''} aria-pressed={openOnly}
              onClick={() => setOpenOnly(!openOnly)}>Still open only</button>
            <button type="button" className={withIdle ? 'on' : ''} aria-pressed={withIdle}
              onClick={() => setWithIdle(!withIdle)}>Show idle notices</button>
          </div>
          <PeriodPicker value={periodId} onChange={setPeriodId} />
        </div>
      </header>

      {loading && <Loading />}
      <ErrorBox error={error} />

      {data && data.alerts.length === 0 && (
        <div className="state-box">No alerts for this choice. Try a longer period or "All".</div>
      )}

      {data && sortAlerts(data.alerts).map(a => {
        const m = machineById(a.machine);
        return (
          <article key={a.id} className={'alert-item ' + a.severity}>
            <div className="alert-top">
              <SeverityBadge severity={a.severity} />
              <span className="swatch" style={{ background: m.color }} />
              <span className="alert-title">{m.name}: {RULE_NAMES[a.rule] || a.rule}</span>
              {a.kind === 'sensor' && <span className="badge info">Meter, not machine</span>}
              {a.open && <span className="badge critical">Still open</span>}
              {(acks[a.id] || a.acknowledged) && <span className="badge good">Handled</span>}
              <span className="alert-when">{a.from} to {a.to}</span>
            </div>
            <p className="alert-text">{a.explanation}</p>
            {a.data_suspect && a.data_suspect.length > 0 && (
              <p className="alert-source">Data may be wrong here: a meter problem ({a.data_suspect.join(', ')}) happened at the same time.</p>
            )}
            {a.standard && (
              <p className="alert-source">
                Based on: {a.standard}{a.source && <> - <a href={a.source} target="_blank" rel="noreferrer">source</a></>}
              </p>
            )}
            <AckBox alert={a} ack={acks[a.id]} onDone={ack => setAcks({ ...acks, [a.id]: ack })} />
          </article>
        );
      })}
    </>
  );
}

// "Mark as handled": who looked at the alert and what they did. The name is remembered on this browser.
function AckBox({ alert, ack, onDone }) {
  const [open, setOpen] = useState(false);
  const [by, setBy] = useState(() => localStorage.getItem('ack_by') || '');
  const [note, setNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const done = ack || (alert.acknowledged
    ? { acked_by: alert.acked_by, acked_at: alert.acked_at, ack_note: alert.ack_note } : null);

  if (done) {
    return (
      <p className="alert-source">
        Handled by <strong>{done.acked_by}</strong>{done.acked_at ? ' on ' + done.acked_at + ' (plant time)' : ''}
        {done.ack_note ? ': ' + done.ack_note : ''}
      </p>
    );
  }
  if (!open) {
    return <button type="button" className="btn ack-btn" onClick={() => setOpen(true)}>Mark as handled</button>;
  }
  const save = event => {
    event.preventDefault();
    setSaving(true);
    setError(null);
    acknowledge(alert.id, by.trim(), note.trim())
      .then(result => {
        localStorage.setItem('ack_by', by.trim());
        onDone(result);
      })
      .catch(setError)
      .finally(() => setSaving(false));
  };
  return (
    <form className="ack-form" onSubmit={save}>
      <label>Your name
        <input className="input" value={by} maxLength={80} required onChange={e => setBy(e.target.value)} />
      </label>
      <label>What was done (optional)
        <input className="input" value={note} maxLength={500} placeholder="e.g. electrician checked the wiring"
          onChange={e => setNote(e.target.value)} />
      </label>
      <button type="submit" className="btn primary" disabled={saving || !by.trim()}>{saving ? 'Saving...' : 'Save'}</button>
      <button type="button" className="btn" onClick={() => setOpen(false)}>Cancel</button>
      <ErrorBox error={error} />
    </form>
  );
}

// Worst first: open, then critical, then newest
function sortAlerts(alerts) {
  const rank = { critical: 0, warning: 1, info: 2 };
  return [...alerts].sort((a, b) =>
    (b.open - a.open) || (rank[a.severity] - rank[b.severity]) || b.from.localeCompare(a.from));
}
