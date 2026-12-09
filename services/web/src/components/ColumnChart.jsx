// src/components/ColumnChart.jsx - stacked columns: one column per day, one coloured block per machine
//
// Hover a block to see that machine's value on that day; the total sits on top of each column.
// Blocks are square and separated by a 2px white gap so neighbouring colours never touch.

import { useState } from 'react';
import { niceTicks, shortNum, tooltipLeft, useWidth } from './chartKit.js';
import { fmt } from '../plant.js';

const PAD = { top: 30, right: 8, bottom: 28, left: 48 };
const GAP = 2;

export default function ColumnChart({ columns, keys, unit, height = 260, decimals = 0 }) {
  // columns: [{label, values: {key: number|null}}]; keys: [{id, name, color}]
  const [ref, width] = useWidth();
  const [hover, setHover] = useState(null);

  const totals = columns.map(c => keys.reduce((sum, k) => sum + (c.values[k.id] || 0), 0));
  const ticks = niceTicks(Math.max(...totals, 0) * 1.08);
  const top = ticks[ticks.length - 1];
  const innerW = Math.max(10, width - PAD.left - PAD.right);
  const innerH = height - PAD.top - PAD.bottom;
  const slot = innerW / Math.max(1, columns.length);
  const barW = Math.max(4, Math.min(48, slot * 0.7));
  const y = v => PAD.top + innerH - (v / top) * innerH;
  const showTotals = barW >= 22;                      // only label when the number fits
  const labelEvery = Math.max(1, Math.ceil(56 / slot)); // thin the day labels when columns are narrow

  return (
    <div className="chart-wrap" ref={ref}>
      <div className="legend">
        {keys.map(k => (
          <span key={k.id} className="legend-item" style={{ cursor: 'default' }}>
            <span className="swatch" style={{ background: k.color }} />{k.name}
          </span>
        ))}
      </div>
      <svg className="chart-svg" width={width} height={height} role="img" aria-label={'Column chart in ' + unit}
        onMouseLeave={() => setHover(null)}>
        {ticks.map(t => (
          <g key={t}>
            <line x1={PAD.left} x2={PAD.left + innerW} y1={y(t)} y2={y(t)} stroke="var(--grid)" />
            <text x={PAD.left - 8} y={y(t) + 4} textAnchor="end">{shortNum(t)}</text>
          </g>
        ))}
        <text x={PAD.left - 8} y={10} textAnchor="end" style={{ fontWeight: 600 }}>{unit}</text>
        <line x1={PAD.left} x2={PAD.left + innerW} y1={y(0)} y2={y(0)} stroke="var(--axis)" />

        {columns.map((c, ci) => {
          const cx = PAD.left + slot * ci + (slot - barW) / 2;
          let running = 0;
          return (
            <g key={c.label}>
              {keys.map(k => {
                const v = c.values[k.id] || 0;
                if (v <= 0) return null;
                const y1 = y(running + v);
                const h = Math.max(0, y(running) - y1 - GAP);
                running += v;
                const active = hover && hover.ci === ci && hover.key === k.id;
                return (
                  <rect key={k.id} x={cx} y={y1} width={barW} height={h} fill={k.color}
                    opacity={hover && !active ? 0.55 : 1}
                    onMouseEnter={() => setHover({ ci, key: k.id, px: cx + barW / 2 })} />
                );
              })}
              {showTotals && totals[ci] > 0 && (
                <text x={cx + barW / 2} y={y(totals[ci]) - 5} textAnchor="middle" style={{ fill: 'var(--text)' }}>
                  {shortNum(Math.round(totals[ci]))}
                </text>
              )}
              {ci % labelEvery === 0 && <text x={cx + barW / 2} y={height - 8} textAnchor="middle">{c.label}</text>}
            </g>
          );
        })}
      </svg>
      {hover && (
        <div className="tooltip" style={{ left: tooltipLeft(hover.px, width), top: 40 }}>
          <div className="tooltip-title">{columns[hover.ci].label}</div>
          {keys.map(k => (
            <div className="tooltip-row" key={k.id} style={{ fontWeight: k.id === hover.key ? 700 : 400 }}>
              <span><span className="swatch" style={{ background: k.color }} />{k.name}</span>
              <strong>{columns[hover.ci].values[k.id] === null || columns[hover.ci].values[k.id] === undefined
                ? 'no data' : fmt(columns[hover.ci].values[k.id], decimals) + ' ' + unit}</strong>
            </div>
          ))}
          <div className="tooltip-row" style={{ borderTop: '1px solid var(--border)', marginTop: 4, paddingTop: 4 }}>
            <span>Whole plant</span><strong>{fmt(totals[hover.ci], decimals) + ' ' + unit}</strong>
          </div>
        </div>
      )}
    </div>
  );
}
