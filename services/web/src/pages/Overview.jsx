// src/pages/Overview.jsx - the owner's first screen: what it cost, what was wasted, what is running now
//
// Every number comes from a tool (the same tools the copilot uses); nothing is calculated here
// except adding up machines for a chart.

import { Link } from 'react-router-dom';
import { tool } from '../api.js';
import { usePlant } from '../App.jsx';
import BarChart from '../components/BarChart.jsx';
import LineChart from '../components/LineChart.jsx';
import { Card, ErrorBox, HealthBadge, Loading, PeriodPicker, StateBadge } from '../components/ui.jsx';
import { fmt, site, loadSeries, machines, machineById, periodById, periodWindow, windowArgs } from '../plant.js';
import useData from '../useData.js';

const USEFUL = { id: 'useful', name: 'While producing', color: 'var(--accent)' };
const WASTE = { id: 'waste', name: 'While idle (wasted)', color: 'var(--m8)' };   // the same amber as the palette's slot 8

async function loadOverview(asOf, period) {
  const win = periodWindow(asOf, period);
  const args = windowArgs(win);
  const [cost, savings, power] = await Promise.all([
    tool('get_energy_cost', args),
    tool('estimate_savings', args),
    loadSeries('p_total', machines().map(m => m.id), win, period.grain),
  ]);
  return { win, cost, savings, power };
}

export default function Overview() {
  const { asOf, status, healthOf, periodId, setPeriodId } = usePlant();
  const period = periodById(periodId);
  const { data, error, loading } = useData(
    () => (asOf ? loadOverview(asOf, period) : new Promise(() => {})), [asOf, periodId]);

  return (
    <>
      <section className="hero">
        <div className="hero-top">
          <div>
            <h1 className="hero-title">Your plant at a glance</h1>
            <p className="hero-sub">What your electricity cost, how much was wasted, and what you could save.</p>
          </div>
          <PeriodPicker value={periodId} onChange={setPeriodId} />
        </div>
        {loading && <Loading />}
        <ErrorBox error={error} />
        {data && (
          <div className="hero-stats">
            <HeroStat label="Electricity cost" value={fmt(data.cost.plant_total.cost_aed)} unit={site().currency}
              hint={fmt(data.cost.plant_total.energy_kwh) + ' kWh used'} />
            <HeroStat label="Wasted while machines sat idle" value={fmt(data.cost.plant_total.idle_cost_aed)} unit={site().currency}
              hint={fmt(data.cost.plant_total.idle_share_of_energy_pct) + ' % of the electricity did no work'} warn />
            <HeroStat label="You could save each year" value={fmt(data.savings.rows.reduce((total, r) => total + r.annualised_aed, 0))}
              unit={site().currency} hint="By switching machines off when they sit idle" good />
          </div>
        )}
      </section>

      <h2 className="section-title">Your machines right now</h2>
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
                <div className="machine-kw">{fmt(s.p_total_kw, 1)}<span className="stat-unit">kW in use now</span></div>
                <div className="meter" title={fmt(pct) + ' % of its rated power'}><div style={{ width: pct + '%' }} /></div>
                <div className="machine-foot"><span>Last reading {s.last_reading.slice(11)}
                  {s.minutes_since_reading >= 1 && ' (' + fmt(s.minutes_since_reading) + ' min ago)'}</span></div>
                {row && (
                  <div className="machine-foot">
                    <span>Idle waste</span>
                    <strong>{fmt(row.idle_cost_aed)} {site().currency}</strong>
                  </div>
                )}
              </Link>
            );
          })}
        </div>
      )}

      {data && (
        <>
          <Card title="How hard each machine worked"
            help="Higher line = more electricity used. Near zero = switched off. A shaded gap means the meter sent nothing then (not zero use).">
            <LineChart times={data.power.times} unit="kW" openFrom={data.power.openFrom}
              series={machines().map(m => ({ id: m.id, name: m.name, color: m.color, values: data.power.series[m.id] }))} />
          </Card>

            <Card title="Where the money went"
              help="Cost per machine. The yellow part was paid while the machine was on but not making anything."
              table={<CostTable rows={data.cost.rows} />}>
              <BarChart unit={site().currency} parts={[USEFUL, WASTE]}
                rows={data.cost.rows.map(r => {
                  const m = machineById(r.machine);
                  return { id: r.machine, name: m.name, color: m.color,
                    values: { useful: r.cost_aed - r.idle_cost_aed, waste: r.idle_cost_aed } };
                })} />
            </Card>
          <p className="foot-link"><Link to="/data">Can I trust these numbers? See how complete the meter data is</Link></p>

        </>
      )}
    </>
  );
}

// Table views (same numbers as the charts, for screen readers and exact reading)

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

function HeroStat({ label, value, unit, hint, warn, good }) {
  return (
    <div className={'hero-stat' + (warn ? ' warn' : '') + (good ? ' good' : '')}>
      <div className="hero-stat-label">{label}</div>
      <div className="hero-stat-val">{value}<span>{unit}</span></div>
      <div className="hero-stat-hint">{hint}</div>
    </div>
  );
}
