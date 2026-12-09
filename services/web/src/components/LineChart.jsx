// src/components/LineChart.jsx - power over time for one or more machines
//
// Reading guide for the user is built in:
//   - hover anywhere: a vertical line snaps to the nearest time and the box lists every machine
//   - click a machine in the legend to hide or show it (its colour never changes)
//   - grey stripes = the meter sent nothing: the line breaks there (missing data, NOT zero)
//   - dashed lines = limits from the standards (warning / critical), labelled in words

import { useMemo, useState } from 'react';
import { niceTicks, shortNum, tooltipLeft, useWidth } from './chartKit.js';
import { dayLabel, fmt, formatLocal, localHourMinute } from '../plant.js';

const PAD = { top: 26, right: 16, bottom: 28, left: 48 };

export default function LineChart({ times, series, unit, height = 280, limits = [], decimals = 1, shadeGaps = true, breakNote, openFrom = null }) {
  const [ref, width] = useWidth();
  const [hidden, setHidden] = useState({});
  const [hover, setHover] = useState(null);

  const visible = series.filter(s => !hidden[s.id]);
  const innerW = Math.max(10, width - PAD.left - PAD.right);
  const innerH = height - PAD.top - PAD.bottom;
  const n = times.length;
  const stepMs = n > 1 ? times[1] - times[0] : 3600000;

  // Y scale from the visible data and the limit lines
  const maxY = useMemo(() => {
    let m = 0;
    for (const s of visible) for (const v of s.values) if (v !== null && v > m) m = v;
    for (const l of limits) if (l.value > m) m = l.value;
    return m;
  }, [visible, limits]);
  const ticks = niceTicks(maxY * 1.05);
  const top = ticks[ticks.length - 1];
  const x = i => PAD.left + (n <= 1 ? 0 : (i / (n - 1)) * innerW);
  const y = v => PAD.top + innerH - (v / top) * innerH;

  // First point whose period still contains the open (not final) piece; -1 = everything is final
  const openIdx = openFrom === null ? -1 : times.findIndex(t => t + stepMs > openFrom);

  // Line path with breaks wherever a value is missing
  function pathFor(values) {
    let d = '';
    let pen = false;
    values.forEach((v, i) => {
      if (v === null) {
        pen = false;
        return;
      }
      d += (pen ? 'L' : 'M') + x(i).toFixed(1) + ',' + y(v).toFixed(1);
      pen = true;
    });
    return d;
  }

  // Missing stretches: where any visible machine has no value
  const gaps = useMemo(() => {
    const out = [];
    if (!shadeGaps) return out;               // here a break means 'not measured', not 'meter offline'
    let startIdx = null;
    for (let i = 0; i <= n; i++) {
      const missing = i < n && visible.some(s => s.values[i] === null);
      if (missing && startIdx === null) startIdx = i;
      if (!missing && startIdx !== null) {
        out.push([startIdx, i - 1]);
        startIdx = null;
      }
    }
    return out;
  }, [visible, n, shadeGaps]);

  // X axis ticks: hours for one day, days otherwise
  const xTicks = useMemo(() => {
    const out = [];
    const spanDays = (n * stepMs) / 86400000;
    const oneDay = spanDays <= 1.01;
    let lastX = -Infinity;
    times.forEach((t, i) => {
      // Tick at plant time (zone from config): every 3 hours for one day, else at plant midnight
      const { hour, minute } = localHourMinute(t);
      if (minute !== 0 || (oneDay ? hour % 3 !== 0 : hour !== 0)) return;
      const px = PAD.left + (n <= 1 ? 0 : (i / (n - 1)) * innerW);
      if (px - lastX < 78) return;                    // too close to the previous label: skip it
      lastX = px;
      out.push({ i, label: oneDay ? formatLocal(t, false) : dayLabel(t) });
    });
    return out;
  }, [times, n, stepMs, innerW]);

  function onMove(event) {
    const box = event.currentTarget.getBoundingClientRect();
    const px = event.clientX - box.left;
    const i = Math.round(((px - PAD.left) / innerW) * (n - 1));
    if (i < 0 || i >= n) {
      setHover(null);
      return;
    }
    setHover({ i, px: x(i) });
  }

  return (
    <div className="chart-wrap" ref={ref}>
      {series.length > 1 && (
        <div className="legend" role="group" aria-label="Show or hide machines">
          {series.map(s => (
            <button key={s.id} type="button" className={'legend-item' + (hidden[s.id] ? ' off' : '')}
              aria-pressed={!hidden[s.id]} onClick={() => setHidden({ ...hidden, [s.id]: !hidden[s.id] })}>
              <span className="legend-key" style={{ background: s.color }} />
              {s.name}
            </button>
          ))}
          <span className="legend-hint">Click a name to hide or show it</span>
        </div>
      )}

      <svg className="chart-svg" width={width} height={height} onMouseMove={onMove} onMouseLeave={() => setHover(null)}
        role="img" aria-label={'Line chart in ' + unit}>
        {/* Missing data: hatched bands */}
        <defs>
          <pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" fill="#ffffff" />
            <line x1="0" y1="0" x2="0" y2="6" stroke="#dcdcdc" strokeWidth="2" />
          </pattern>
        </defs>
        {gaps.map(([a, b]) => (
          <rect key={a} x={x(a) - (innerW / Math.max(1, n - 1)) / 2} y={PAD.top}
            width={Math.max(2, x(b) - x(a) + innerW / Math.max(1, n - 1))} height={innerH} fill="url(#hatch)" />
        ))}

        {openIdx >= 0 && (
          <rect x={x(openIdx) - (innerW / Math.max(1, n - 1)) / 2} y={PAD.top}
            width={PAD.left + innerW - x(openIdx) + (innerW / Math.max(1, n - 1)) / 2} height={innerH}
            fill="var(--accent-light)" />
        )}

        {/* Grid and Y axis */}
        {ticks.map(t => (
          <g key={t}>
            <line x1={PAD.left} x2={PAD.left + innerW} y1={y(t)} y2={y(t)} stroke="var(--grid)" />
            <text x={PAD.left - 8} y={y(t) + 4} textAnchor="end">{shortNum(t)}</text>
          </g>
        ))}
        <text x={PAD.left - 8} y={10} textAnchor="end" style={{ fontWeight: 600 }}>{unit}</text>
        <line x1={PAD.left} x2={PAD.left + innerW} y1={y(0)} y2={y(0)} stroke="var(--axis)" />
        {xTicks.map(t => (
          <text key={t.i} x={x(t.i)} y={height - 8} textAnchor="middle">{t.label}</text>
        ))}

        {/* Limit lines from the standards */}
        {limits.map(l => (
          <g key={l.label}>
            <line x1={PAD.left} x2={PAD.left + innerW} y1={y(l.value)} y2={y(l.value)}
              stroke={l.color} strokeDasharray="6 4" strokeWidth="1.5" />
            <text x={PAD.left + innerW - 4} y={y(l.value) - 5} textAnchor="end" style={{ fill: l.color, fontWeight: 600 }}>
              {l.label}
            </text>
          </g>
        ))}

        {/* The lines */}
        {visible.map(s => (
          <path key={s.id} d={pathFor(s.values)} fill="none" stroke={s.color} strokeWidth="2"
            strokeLinejoin="miter" strokeLinecap="square" />
        ))}

        {/* Hover: crosshair and square markers */}
        {hover && (
          <g>
            <line x1={hover.px} x2={hover.px} y1={PAD.top} y2={PAD.top + innerH} stroke="var(--text-light)" />
            {visible.map(s => (s.values[hover.i] === null ? null : (
              <rect key={s.id} x={hover.px - 4} y={y(s.values[hover.i]) - 4} width="8" height="8"
                fill={s.color} stroke="#ffffff" strokeWidth="2" />
            )))}
          </g>
        )}
      </svg>

      {hover && (
        <div className="tooltip" style={{ left: tooltipLeft(hover.px, width), top: 40 }}>
          <div className="tooltip-title">{formatLocal(times[hover.i])}{openIdx >= 0 && hover.i >= openIdx ? ' (so far)' : ''}</div>
          {visible.map(s => (
            <div className="tooltip-row" key={s.id}>
              <span><span className="legend-key" style={{ background: s.color }} />{s.name}</span>
              <strong>{s.values[hover.i] === null ? 'no data' : fmt(s.values[hover.i], decimals) + ' ' + unit}</strong>
            </div>
          ))}
        </div>
      )}

      {breakNote && <div className="chart-note">{breakNote}</div>}
      {openIdx >= 0 && (
        <div className="chart-note">
          <span className="key"><span className="gap-key" style={{ background: 'var(--accent-light)' }} /> Green area at the end:
            still filling in. These newest minutes are not final yet and will change as readings arrive.</span>
        </div>
      )}
      {gaps.length > 0 && (
        <div className="chart-note">
          <span className="key"><span className="gap-key" /> Striped area: the meter sent no readings. This time is
            counted as missing, never as zero.</span>
        </div>
      )}
    </div>
  );
}
