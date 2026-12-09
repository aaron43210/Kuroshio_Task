// src/pages/Machines.jsx - one machine in detail: is it healthy, how hard it works, what it used
//
// The unbalance charts draw the limits from the standards (get_reference 'thresholds'), so the
// owner sees the line a machine must stay under, with its name in words.

import { useParams } from 'react-router-dom';
import { tool } from '../api.js';
import { usePlant } from '../App.jsx';
import LineChart from '../components/LineChart.jsx';
import { Card, ErrorBox, HEALTH, HealthBadge, Loading, PeriodPicker, StateBadge, StatTile } from '../components/ui.jsx';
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
      <header className="page-header">
        <div>
          <h1 className="page-title">{machine.name}</h1>
          <p className="page-sub">This machine {machine.role}.</p>
          <div className="verdict">
            <HealthBadge health={risk ? risk.health : null} />
            {now && <StateBadge state={now.state} />}
            {risk && <span>{risk.rank === 1 && risk.health !== 'good'
              ? 'Needs attention first of all ' + machines().length + ' machines.'
              : HEALTH[risk.health].word + ' - rank ' + risk.rank + ' of ' + machines().length + ' by risk.'}</span>}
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
          hint={pct === null ? '' : fmt(pct) + ' % of its ' + fmt(machine.ratedKw) + ' kW maximum'} />
        <StatTile icon="money" label="Cost in period" value={total ? fmt(total.cost_aed) : '-'} unit={site().currency}
          hint={total ? fmt(total.energy_kwh) + ' kWh used' : ''} />
        <StatTile icon="idle" label="Wasted while idle" value={total ? fmt(total.idle_cost_aed) : '-'} unit={site().currency}
          hint={total ? fmt(total.idle_h, 1) + ' hours on but not producing' : ''} />
        <StatTile icon="alert" label="Motor health (unbalance)"
          value={risk && risk.current_unbalance_now_pct !== null ? fmt(risk.current_unbalance_now_pct, 1) : '-'} unit="%"
          hint={data ? 'Check soon above ' + data.limits.current_unbalance.warning_pct + ' %, act above ' +
            data.limits.current_unbalance.critical_pct + ' %' : ''} />
        <StatTile icon="chart" label="Risk score" value={risk ? fmt(risk.score) : '-'} unit=""
          hint="0 = nothing to worry about" />
      </div>

      {risk && (
        <Card title="What to know" help="Why this machine has its health verdict, worst first.">
          <ul style={{ paddingLeft: 18 }}>
            {risk.reasons.map(r => <li key={r}>{r}</li>)}
          </ul>
        </Card>
      )}

      {data && (
        <>
          <Card title="Power drawn over time"
            help="How hard the machine worked. Flat near zero = off; low and flat = idle; high = producing.">
            <LineChart times={data.power.times} unit="kW"
              series={[{ id, name: machine.name, color: machine.color, values: data.power.series[id] }]} />
          </Card>

          <Card title="Current unbalance (motor health)"
            help={'How unequal the current is on the 3 lines. A rising line is an early warning of a motor or wiring fault. Limits: ' +
              data.limits.current_unbalance.clause + ' (' + data.limits.current_unbalance.standard.split(':')[0] + ').'}>
            <LineChart times={data.iUnbal.times} unit="%" decimals={2} shadeGaps={false}
              limits={limitLines(data.limits.current_unbalance)}
              breakNote="Breaks in the line: the machine was off or lightly loaded, when unbalance is not judged."
              series={[{ id, name: machine.name, color: machine.color, values: data.iUnbal.series[id] }]} />
          </Card>

          <details className="more">
            <summary>Technical details: the 3 power lines and supply voltage</summary>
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
              <LineChart times={data.vUnbal.times} unit="%" decimals={2} shadeGaps={false}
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
