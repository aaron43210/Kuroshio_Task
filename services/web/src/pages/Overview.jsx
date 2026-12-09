// src/pages/Overview.jsx - the owner's first screen: what it cost, what is running, where the waste is
//
// Every number comes from a tool (the same tools the copilot uses); nothing is calculated here
// except adding up machines for a chart.

import { Link } from 'react-router-dom';
import { tool } from '../api.js';
import { usePlant } from '../App.jsx';
import BarChart from '../components/BarChart.jsx';
import ColumnChart from '../components/ColumnChart.jsx';
import LineChart from '../components/LineChart.jsx';
import { Card, ErrorBox, HealthBadge, Loading, PeriodPicker, StateBadge, StatTile } from '../components/ui.jsx';
import { fmt, shortDayLabel, site, formatLocal, loadSeries, machines, machineById, parseLocal, PERIODS, periodWindow, windowArgs } from '../plant.js';
import useData from '../useData.js';

const USEFUL = { id: 'useful', name: 'While producing', color: 'var(--accent)' };
const WASTE = { id: 'waste', name: 'While idle (waste)', color: '#f2a600' };

async function loadOverview(asOf, period) {
  const win = periodWindow(asOf, period);
  const args = windowArgs(win);
  const daily = period.id === 'day'
    ? loadSeries('energy_kwh', machines().map(m => m.id), win, 'hour')
    : tool('get_energy_cost', { ...args, group_by: 'day' });
  const [cost, carbon, savings, perDay, power] = await Promise.all([
    tool('get_energy_cost', args),
    tool('get_carbon_footprint', args),
    tool('estimate_savings', args),
    daily,
    loadSeries('p_total', machines().map(m => m.id), win, period.grain),
  ]);
  return { win, cost, carbon, savings, perDay, power };
}

// Daily (or hourly) columns: {label, values: {machine: kWh}}
function toColumns(perDay, isDay) {
  if (isDay) {
    return perDay.times.map((t, i) => {
      const values = {};
      for (const id of machines().map(m => m.id)) values[id] = perDay.series[id][i];
      return { label: formatLocal(t, false).slice(0, 2), values };
    });
  }
  const byDay = new Map();
  for (const row of perDay.rows) {
    if (!byDay.has(row.period)) byDay.set(row.period, {});
    byDay.get(row.period)[row.machine] = row.energy_kwh;
  }
  return [...byDay.entries()].sort().map(([day, values]) => ({ label: shortDayLabel(parseLocal(day + ' 00:00')), values }));
}

export default function Overview() {
  const { asOf, status, healthOf, periodId, setPeriodId } = usePlant();
  const period = PERIODS.find(p => p.id === periodId);
  const { data, error, loading } = useData(
    () => (asOf ? loadOverview(asOf, period) : new Promise(() => {})), [asOf, periodId]);

  const keys = machines().map(m => ({ id: m.id, name: m.name, color: m.color }));

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">Plant overview</h1>
          <p className="page-sub">Cost, waste and machine health at a glance. Click a machine for its details.</p>
        </div>
        <div className="filters"><PeriodPicker value={periodId} onChange={setPeriodId} /></div>
      </header>

      {loading && <Loading />}
      <ErrorBox error={error} />

      {data && (
        <>

          <div className="stats-row">
            <StatTile icon="money" label="Electricity cost" value={fmt(data.cost.plant_total.cost_aed)} unit={site().currency}
              hint={fmt(data.cost.plant_total.energy_kwh) + ' kWh used, before ' + site().vat_pct + ' % VAT'} />
            <StatTile icon="idle" label="Wasted while idle" value={fmt(data.cost.plant_total.idle_cost_aed)} unit={site().currency}
              hint={fmt(data.cost.plant_total.idle_share_of_energy_pct, 1) + ' % of the energy did no work'} />
            <StatTile icon="energy" label="Could save per year"
              value={fmt(data.savings.rows.reduce((total, r) => total + r.annualised_aed, 0))} unit={site().currency}
              hint={'By switching idle machines off (' + data.savings.rule + ')'} />
            <StatTile icon="leaf" label="Carbon (CO2)"
              value={fmt(data.carbon.rows.reduce((total, r) => total + r.co2_kg_measured, 0))} unit="kg"
              hint="From the grid electricity used" />
            <StatTile icon="alert" label="Machines needing attention"
              value={fmt(machines().filter(m => healthOf(m.id) && healthOf(m.id) !== 'good').length)}
              unit={'of ' + machines().length}
              hint="Health over the last 7 days" />
          </div>
        </>
      )}

      {status && (
        <div className="machines-row">
          {machines().map(mm => status.machines.find(s => s.machine === mm.id)).filter(Boolean).map(s => {
            const m = machineById(s.machine);
            const pct = m.ratedKw ? Math.min(100, (s.p_total_kw / m.ratedKw) * 100) : 0;
            const row = data ? data.cost.rows.find(r => r.machine === s.machine) : null;   // this machine in the period
            return (
              <Link key={s.machine} to={'/machines/' + s.machine} className="machine-card" title={'Open ' + m.name}>
                <div className="machine-name"><span className="swatch" style={{ background: m.color }} />{m.name}</div>
                <div style={{ marginTop: 8, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <HealthBadge health={healthOf(s.machine)} /><StateBadge state={s.state} />
                </div>
                <div className="machine-kw">{fmt(s.p_total_kw, 1)}<span className="stat-unit">kW now</span></div>
                <div className="meter" title={fmt(pct) + ' % of its rated power'}><div style={{ width: pct + '%' }} /></div>
                <div className="machine-foot"><span>{fmt(pct)} % of {fmt(m.ratedKw)} kW max</span></div>
                {row && (
                  <div className="machine-foot">
                    <span>{fmt(row.energy_kwh)} kWh</span>
                    <span>{fmt(row.idle_cost_aed)} {site().currency} idle</span>
                  </div>
                )}
              </Link>
            );
          })}
        </div>
      )}

      {data && (
        <>
          <Card title="Load: power drawn by each machine"
            help="Higher line = more electricity at that moment; near zero = switched off. Gaps are missing data (meter outage), never zero. Move the mouse over the chart to read values.">
            <LineChart times={data.power.times} unit="kW"
              series={machines().map(m => ({ id: m.id, name: m.name, color: m.color, values: data.power.series[m.id] }))} />
          </Card>

          <div className="grid-2 mb">
            <Card title={period.id === 'day' ? 'Electricity used each hour' : 'Electricity used each day'}
              help="Each column is one period; each coloured block is one machine. Taller column = more electricity."
              table={<ColumnTable columns={toColumns(data.perDay, period.id === 'day')} />}>
              <ColumnChart columns={toColumns(data.perDay, period.id === 'day')} keys={keys} unit="kWh" />
            </Card>

            <Card title="Where the money went"
              help="Electricity cost per machine. The yellow part was spent while the machine was on but not producing."
              table={<CostTable rows={data.cost.rows} />}>
              <BarChart unit={site().currency} parts={[USEFUL, WASTE]}
                rows={data.cost.rows.map(r => {
                  const m = machineById(r.machine);
                  return { id: r.machine, name: m.name, color: m.color,
                    values: { useful: r.cost_aed - r.idle_cost_aed, waste: r.idle_cost_aed } };
                })} />
            </Card>
          </div>

        </>
      )}
    </>
  );
}

// Table views (same numbers as the charts, for screen readers and exact reading)

function ColumnTable({ columns }) {
  return (
    <div className="table-wrap"><table className="data">
      <thead><tr><th>Period</th>{machines().map(m => <th key={m.id} className="num">{m.name}</th>)}</tr></thead>
      <tbody>
        {columns.map(c => (
          <tr key={c.label}><td>{c.label}</td>
            {machines().map(m => <td key={m.id} className="num">{c.values[m.id] == null ? 'no data' : fmt(c.values[m.id])}</td>)}</tr>
        ))}
      </tbody>
    </table></div>
  );
}

function CostTable({ rows }) {
  return (
    <div className="table-wrap"><table className="data">
      <thead><tr><th>Machine</th><th className="num">kWh</th><th className="num">Cost {site().currency}</th><th className="num">Idle {site().currency}</th><th className="num">Data coverage</th></tr></thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.machine}><td>{machineById(r.machine).name}</td><td className="num">{fmt(r.energy_kwh)}</td>
            <td className="num">{fmt(r.cost_aed)}</td><td className="num">{fmt(r.idle_cost_aed)}</td>
            <td className="num">{fmt(r.coverage_pct, 1)} %</td></tr>
        ))}
      </tbody>
    </table></div>
  );
}
