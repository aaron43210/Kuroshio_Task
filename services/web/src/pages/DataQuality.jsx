// src/pages/DataQuality.jsx - can you trust the numbers? Coverage per machine, missing hours, refused readings
//
// The point of this page: when a meter goes quiet, the hours are MISSING (shown here), never zero energy.

import { tool } from '../api.js';
import { usePlant } from '../App.jsx';
import BarChart from '../components/BarChart.jsx';
import { Card, ErrorBox, Loading, PeriodPicker } from '../components/ui.jsx';
import { fmt, intervalS, machineById, machines, PERIODS, periodWindow, windowArgs } from '../plant.js';
import useData from '../useData.js';

// Plain words for each refusal reason the ingest filters use
const REASONS = {
  schema: 'Reading was badly formed',
  not_finite: 'Value was not a number',
  negative_current: 'Current below zero (impossible)',
  voltage_out_of_range: 'Voltage far outside normal',
  power_out_of_range: 'Power far above the machine maximum',
  future_ts: 'Time stamp in the future (meter clock wrong)',
  too_old: 'Reading arrived far too late',
  conflicting_duplicate: 'Same time sent twice with different values',
  unknown_machine: 'Machine is not on the plant list',
};

export default function DataQuality() {
  const { asOf, periodId, setPeriodId } = usePlant();
  const period = PERIODS.find(p => p.id === periodId);
  const { data, error, loading } = useData(
    () => (asOf ? tool('get_data_quality', windowArgs(periodWindow(asOf, period))) : new Promise(() => {})),
    [asOf, periodId]);

  const refusals = [];
  if (data) {
    for (const [machine, reasons] of Object.entries(data.refusals_by_reason)) {
      for (const [reason, count] of Object.entries(reasons)) refusals.push({ machine, reason, count });
    }
  }
  const gaps = [];
  if (data) {
    for (const [machine, list] of Object.entries(data.missing_windows)) {
      for (const w of list) gaps.push({ machine, ...w });
    }
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">Data quality</h1>
          <p className="page-sub">How complete the meter data is. When a meter stops, those hours are counted as
            missing, not as zero electricity, so totals are never quietly too low.</p>
        </div>
        <div className="filters"><PeriodPicker value={periodId} onChange={setPeriodId} /></div>
      </header>

      {loading && <Loading />}
      <ErrorBox error={error} />

      {data && (
        <>
          <Card title="How much of the time each meter reported"
            help={'100 % = a reading every ' + intervalS() + ' seconds for the whole period. Lower = some time is missing.'}
            table={<CoverageTable rows={data.rows} />}>
            <BarChart unit="%" decimals={2} parts={[{ id: 'c', name: 'Coverage', color: 'var(--accent)' }]}
              rows={data.rows.map(r => {
                const m = machineById(r.machine);
                return { id: r.machine, name: m.name, color: m.color, values: { c: r.coverage_pct } };
              })} />
          </Card>

          <div className="grid-2 mb">
            <Card title="Times with no data" help="Each row is a stretch when the meter sent nothing usable (an outage or a frozen meter).">
              {gaps.length === 0 ? <div className="state-box">No missing stretches in this period.</div> : (
                <div className="table-wrap"><table className="data">
                  <thead><tr><th>Machine</th><th>From</th><th>To</th><th className="num">Hours</th></tr></thead>
                  <tbody>{gaps.map(g => (
                    <tr key={g.machine + g.from}><td>{machineById(g.machine).name}</td><td>{g.from}</td><td>{g.to}</td>
                      <td className="num">{fmt(g.hours, 1)}</td></tr>
                  ))}</tbody>
                </table></div>
              )}
            </Card>

            <Card title="Readings that were refused" help="Bad readings are kept aside with the reason, never mixed into the totals.">
              {refusals.length === 0 ? <div className="state-box">No refused readings in this period.</div> : (
                <div className="table-wrap"><table className="data">
                  <thead><tr><th>Machine</th><th>Reason</th><th className="num">Count</th></tr></thead>
                  <tbody>{refusals.map(r => (
                    <tr key={r.machine + r.reason}><td>{machineById(r.machine).name}</td>
                      <td>{REASONS[r.reason] || r.reason}</td><td className="num">{fmt(r.count)}</td></tr>
                  ))}</tbody>
                </table></div>
              )}
            </Card>
          </div>
        </>
      )}
    </>
  );
}

function CoverageTable({ rows }) {
  const order = machines().map(m => m.id);
  const sorted = [...rows].sort((a, b) => order.indexOf(a.machine) - order.indexOf(b.machine));
  return (
    <div className="table-wrap"><table className="data">
      <thead><tr><th>Machine</th><th className="num">Coverage</th><th className="num">Missing hours</th>
        <th className="num">Readings</th><th className="num">Copies dropped</th><th className="num">Frozen readings</th></tr></thead>
      <tbody>{sorted.map(r => (
        <tr key={r.machine}><td>{machineById(r.machine).name}</td><td className="num">{fmt(r.coverage_pct, 2)} %</td>
          <td className="num">{fmt(r.missing_h, 1)}</td><td className="num">{fmt(r.n_samples)}</td>
          <td className="num">{fmt(r.n_duplicate)}</td><td className="num">{fmt(r.n_stuck)}</td></tr>
      ))}</tbody>
    </table></div>
  );
}
