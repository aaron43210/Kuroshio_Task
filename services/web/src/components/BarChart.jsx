// src/components/BarChart.jsx - horizontal bars, one per machine, split into parts (e.g. working vs idle)
//
// Sorted biggest first, so the top bar answers "where does most of it go?". Hover a part for its value.

import { useState } from 'react';
import { tooltipLeft, useWidth } from './chartKit.js';
import { fmt } from '../plant.js';

const LABEL_W = 130;
const VALUE_W = 90;
const ROW_H = 34;
const BAR_H = 16;
const GAP = 2;

export default function BarChart({ rows, parts, unit, decimals = 0 }) {
  // rows: [{id, name, color, values: {partId: number}}]; parts: [{id, name, color}]
  const [ref, width] = useWidth();
  const [hover, setHover] = useState(null);

  const sorted = [...rows].sort((a, b) => total(b) - total(a));
  const max = Math.max(...sorted.map(total), 0) || 1;
  const innerW = Math.max(10, width - LABEL_W - VALUE_W);
  const height = sorted.length * ROW_H + 4;

  function total(row) {
    return parts.reduce((sum, p) => sum + (row.values[p.id] || 0), 0);
  }

  return (
    <div className="chart-wrap" ref={ref}>
      {parts.length > 1 && (
        <div className="legend">
          {parts.map(p => (
            <span key={p.id} className="legend-item" style={{ cursor: 'default' }}>
              <span className="swatch" style={{ background: p.color }} />{p.name}
            </span>
          ))}
        </div>
      )}
      <svg className="chart-svg" width={width} height={height} onMouseLeave={() => setHover(null)}
        role="img" aria-label={'Bar chart in ' + unit}>
        {sorted.map((row, ri) => {
          const yTop = ri * ROW_H + (ROW_H - BAR_H) / 2;
          let x = LABEL_W;
          return (
            <g key={row.id}>
              <rect x="0" y={yTop + 3} width="10" height="10" fill={row.color} />
              <text x="16" y={yTop + 12} style={{ fill: 'var(--text)', fontSize: 12 }}>{row.name}</text>
              {parts.map(p => {
                const v = row.values[p.id] || 0;
                const w = (v / max) * innerW;
                const rect = w > 0 ? (
                  <rect key={p.id} x={x} y={yTop} width={Math.max(1, w - GAP)} height={BAR_H} fill={p.color}
                    opacity={hover && !(hover.ri === ri && hover.part === p.id) ? 0.55 : 1}
                    onMouseEnter={() => setHover({ ri, part: p.id, px: x + w / 2, py: yTop })} />
                ) : null;
                x += w;
                return rect;
              })}
              <text x={x + 8} y={yTop + 12} style={{ fill: 'var(--text)', fontWeight: 600 }}>
                {fmt(total(row), decimals)} {unit}
              </text>
            </g>
          );
        })}
      </svg>
      {hover && (
        <div className="tooltip" style={{ left: tooltipLeft(hover.px, width), top: hover.py + 24 }}>
          <div className="tooltip-title">{sorted[hover.ri].name}</div>
          {parts.map(p => (
            <div className="tooltip-row" key={p.id} style={{ fontWeight: p.id === hover.part ? 700 : 400 }}>
              <span><span className="swatch" style={{ background: p.color }} />{p.name}</span>
              <strong>{fmt(sorted[hover.ri].values[p.id], decimals)} {unit}</strong>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
