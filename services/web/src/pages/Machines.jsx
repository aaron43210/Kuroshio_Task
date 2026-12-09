// src/pages/Machines.jsx - one machine in detail: is it healthy, how hard it works, what it used
//
// The unbalance charts draw the limits from the standards (get_reference 'thresholds'), so the
// owner sees the line a machine must stay under, with its name in words.

import { NavLink, useParams } from 'react-router-dom';
import { tool } from '../api.js';
import { usePlant } from '../App.jsx';
import LineChart from '../components/LineChart.jsx';
import { Card, ErrorBox, HealthBadge, Loading, PeriodPicker, StateBadge, StatTile } from '../components/ui.jsx';
import { fmt, site, formatLocal, loadSeries, machines, machineById, PERIODS, periodWindow, windowArgs } from '../plant.js';
import useData from '../useData.js';

async function loadMachine(asOf, period, id) {
  const win = periodWindow(asOf, period);
  const args = windowArgs(win);
  const [cost, power, iUnbal, vUnbal, limits] = await Promise.all([
    tool('get_energy_cost', { ...args, machines: [id] }),
    loadSeries('p_total', [id], win, period.grain),
    loadSeries('i_unbal_pct', [id], win, period.grain),
    loadSeries('v_unbal_pct', [id], win, period.grain),
    tool('get_reference', { topic: 'thresholds' }),
  ]);
  return { id, win, cost, power, iUnbal, vUnbal, limits: limits.electrical };
}

function limitLines(rule) {
  return [
    { value: rule.warning_pct, label: 'Check soon above ' + rule.warning_pct + ' %', color: 'var(--warning)' },
    { value: rule.critical_pct, label: 'Act today above ' + rule.critical_pct + ' %', color: 'var(--critical)' },
  ];
}

export default function Machines() {
  const { id = machines()[0].id } = useParams();
  const { asOf, status, risk: riskAll, periodId, setPeriodId } = usePlant();
  const period = PERIODS.find(p => p.id === periodId);
  const machine = machineById(id);
  const now = status ? status.machines.find(s => s.machine === id) : null;
  const { data: loaded, error, loading } = useData(
    () => (asOf ? loadMachine(asOf, period, id) : new Promise(() => {})), [asOf, periodId, id]);
  // useData keeps the last answer while reloading; after a machine switch that answer is another machine's
  const data = loaded && loaded.id === id ? loaded : null;

  const risk = riskAll ? riskAll.ranking.find(r => r.machine === id) : null;
  const total = data ? data.cost.rows[0] : null;
  const pct = now && machine.ratedKw ? (now.p_total_kw / machine.ratedKw) * 100 : null;

  return (
    <>
      <nav className="machine-tabs" aria-label="Machines">
        {machines().map(m => (
          <NavLink key={m.id} to={'/machines/' + m.id} className={'pill' + (m.id === id ? ' active' : '')}>
            <span className="swatch" style={{ background: m.color }} />{m.name}
          </NavLink>
        ))}
      </nav>

      <header className="page-header">
        <div>
          <h1 className="page-title">{machine.name}</h1>
          <p className="page-sub">This machine {machine.role}.</p>
          <div className="verdict">
            <HealthBadge health={risk ? risk.health : null} />
            {now && <StateBadge state={now.state} />}
            {risk && risk.rank === 1 && risk.health !== 'good' && <span>Look at this machine first.</span>}
          </div>
        </div>
        <div className="filters">
          <PeriodPicker value={periodId} onChange={setPeriodId} />
        </div>
      </header>

      {loading && <Loading />}
      <ErrorBox error={error} />

      <div className="stats-row">
        <StatTile icon="energy" label="Power now" value={now ? fmt(now.p_total_kw, 1) : '-'} unit="kW"
          hint={now ? 'Reading at ' + now.last_reading.slice(11) + (pct === null ? '' : ' · ' + fmt(pct) + ' % of its ' + fmt(machine.ratedKw) + ' kW max') : ''} />
        <StatTile icon="money" label="Electricity cost" value={total ? fmt(total.cost_aed) : '-'} unit={site().currency}
          hint={total ? fmt(total.energy_kwh) + ' kWh used' : ''} />
        <StatTile icon="idle" label="Wasted while idle" value={total ? fmt(total.idle_cost_aed) : '-'} unit={site().currency}
          hint={total ? fmt(total.idle_h, 1) + ' hours on but not producing' : ''} />
      </div>

      {risk && (
        <Card title="What to know" help="Why we gave this machine its health rating, most important first.">
          <ul style={{ paddingLeft: 18 }}>
            {risk.reasons.map(r => <li key={r}>{r.replace(/_/g, ' ')}</li>)}
          </ul>
        </Card>
      )}

      {data && (
        <>
          <Card title="How hard it worked"
            help="Near zero = off. Low and flat = on but idle (wasting money). High = making product.">
            <LineChart times={data.power.times} unit="kW" openFrom={data.power.openFrom}
              series={[{ id, name: machine.name, color: machine.color, values: data.power.series[id] }]} />
          </Card>

          <details className="more">
            <summary>For your electrician: motor and supply checks</summary>
            <Card title="Current unbalance (motor health)"
              help={'How unequal the current is on the 3 lines. A rising line is an early warning of a motor or wiring fault. Limits: ' +
                data.limits.current_unbalance.clause + ' (' + data.limits.current_unbalance.standard.split(':')[0] + ').'}>
              <LineChart times={data.iUnbal.times} openFrom={data.iUnbal.openFrom} unit="%" decimals={2} shadeGaps={false}
                limits={limitLines(data.limits.current_unbalance)}
                breakNote="Breaks in the line: the machine was off or lightly loaded, when unbalance is not judged."
                series={[{ id, name: machine.name, color: machine.color, values: data.iUnbal.series[id] }]} />
            </Card>

            {now && (
            <Card title="Each of the 3 power lines right now"
              help="A three-phase machine takes power through 3 wires. In a healthy machine the 3 numbers in each row are almost equal.">
              <div className="table-wrap"><table className="data">
                <thead><tr><th></th><th className="num">Line 1</th><th className="num">Line 2</th><th className="num">Line 3</th></tr></thead>
                <tbody>
                  <tr><td>Voltage (V)</td>{now.v.map((v, k) => <td key={k} className="num">{fmt(v, 1)}</td>)}</tr>
                  <tr><td>Current (A)</td>{now.i.map((v, k) => <td key={k} className="num">{fmt(v, 1)}</td>)}</tr>
                  <tr><td>Power (kW)</td>{now.p_kw.map((v, k) => <td key={k} className="num">{fmt(v, 2)}</td>)}</tr>
                </tbody>
              </table></div>
            </Card>
            )}

            <Card title="Voltage unbalance (supply quality)"
              help={'How unequal the voltage is on the 3 lines. If it is high on several machines at once, the cause is the grid supply. Limits: ' +
                data.limits.voltage_unbalance.clause + '.'}>
              <LineChart times={data.vUnbal.times} openFrom={data.vUnbal.openFrom} unit="%" decimals={2} shadeGaps={false}
                limits={limitLines(data.limits.voltage_unbalance)}
                series={[{ id, name: machine.name, color: machine.color, values: data.vUnbal.series[id] }]} />
            </Card>
          </details>

          <p className="page-sub">Period: {formatLocal(data.win.start)} to {formatLocal(data.win.end)} (plant time).</p>
        </>
      )}
    </>
  );
}
