// src/components/chartKit.js - small helpers shared by the SVG charts (no chart library needed)

import { useLayoutEffect, useRef, useState } from 'react';

// Width of a container, updated when the window or panels resize
export function useWidth() {
  const ref = useRef(null);
  const [width, setWidth] = useState(600);
  useLayoutEffect(() => {
    if (!ref.current) return undefined;
    // Measure now (before paint), then follow resizes
    const now = Math.floor(ref.current.getBoundingClientRect().width);
    if (now > 0) setWidth(now);
    const observer = new ResizeObserver(entries => {
      const w = Math.floor(entries[0].contentRect.width);
      if (w > 0) setWidth(w);
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

// "Nice" axis ticks: 0 to max in about `count` round steps (1, 2, 2.5, 5 x 10^n)
export function niceTicks(max, count = 4) {
  if (!(max > 0)) return [0, 1];
  const raw = max / count;
  const power = Math.pow(10, Math.floor(Math.log10(raw)));
  let step = power;
  for (const m of [1, 2, 2.5, 5, 10]) {
    if (m * power >= raw) {
      step = m * power;
      break;
    }
  }
  const ticks = [];
  for (let v = 0; v <= max + step * 0.001; v += step) ticks.push(Number(v.toFixed(6)));
  if (ticks[ticks.length - 1] < max) ticks.push(Number((ticks[ticks.length - 1] + step).toFixed(6)));
  return ticks;
}

// Short axis label for a number: 1200 -> 1.2k
export function shortNum(v) {
  if (Math.abs(v) >= 1000) return (v / 1000).toLocaleString('en-GB', { maximumFractionDigits: 1 }) + 'k';
  return v.toLocaleString('en-GB', { maximumFractionDigits: 1 });
}

// Keep a tooltip inside the chart box
export function tooltipLeft(x, width, boxWidth = 190) {
  return x + 14 + boxWidth > width ? Math.max(0, x - boxWidth - 14) : x + 14;
}
