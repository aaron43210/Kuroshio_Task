// src/plant.js - plant facts the screens share, all read from the describe_data tool at start-up:
// machines (names, roles, rated kW), the site (name, currency, VAT), the plant time zone and the
// meter interval. Nothing about the plant is written in the frontend code: change config/*.yaml
// and the dashboard follows.
//
// Also here: periods, number format, plant-time conversion, and the series loader that keeps
// missing data as gaps (never as zero).

import { dashboardSettings, tool } from './api.js';

// Categorical colour slots, in fixed order (validated set). A machine keeps its slot on every chart.
const COLOR_SLOTS = ['var(--m1)', 'var(--m2)', 'var(--m3)', 'var(--m4)', 'var(--m5)', 'var(--m6)', 'var(--m7)', 'var(--m8)'];

// Filled once by loadPlant(); read through the functions below
let PLANT = null;

export async function loadPlant() {
  const [data, dashboard] = await Promise.all([tool('describe_data', {}), dashboardSettings()]);
  PLANT = {
    dashboard,
    site: data.site,
    tz: data.timezone,
    intervalS: data.reading_interval_s,
    machines: data.machines.map((m, k) => ({
      id: m.id, name: m.name, role: m.role, ratedKw: m.rated_kw,
      color: COLOR_SLOTS[k] || 'var(--text-light)',     // more than 8 machines: grey (fold into "Other")
    })),
  };
  return PLANT;
}

export function machines() {
  return PLANT.machines;
}

export function site() {
  return PLANT.site;
}

export function intervalS() {
  return PLANT.intervalS;
}

export function machineById(id) {
  return PLANT.machines.find(m => m.id === id) || { id, name: id, role: '', color: 'var(--text-light)' };
}

// Live refresh, in ms (config dashboard.refresh_s)
export function refreshMs() {
  return PLANT.dashboard.refresh_s * 1000;
}

// Period buttons (config dashboard.periods): each one is a length back from the newest reading (the data's "now")
export function periods() {
  return PLANT.dashboard.periods;
}

// The period with this id; an unknown id (old link) gives the configured default
export function periodById(id) {
  const all = periods();
  return all.find(p => p.id === id) || all.find(p => p.id === PLANT.dashboard.default_period) || all[0];
}

const STEP_MS = { '10min': 600000, hour: 3600000 };

// Plant time. The tools speak 'YYYY-MM-DD HH:MM' in the plant's zone (from config), so convert
// with the browser's time-zone database instead of a fixed offset.

function partsAt(ms) {
  const parts = {};
  const formatter = new Intl.DateTimeFormat('en-CA', {
    timeZone: PLANT.tz, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  for (const p of formatter.formatToParts(new Date(ms))) parts[p.type] = p.value;
  return parts;
}

function offsetAt(ms) {
  // Plant clock minus UTC clock at this instant, in ms (e.g. +4 h for Asia/Dubai)
  const p = partsAt(ms);
  const asUtc = Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour, +p.minute);
  return asUtc - Math.floor(ms / 60000) * 60000;
}

export function parseLocal(text) {
  // '2026-12-06 23:59' (plant time) -> ms since epoch; checked twice in case of a daylight-saving edge
  const naive = Date.parse(text.replace(' ', 'T') + ':00Z');
  let ms = naive - offsetAt(naive);
  ms = naive - offsetAt(ms);
  return ms;
}

export function formatLocal(ms, withDate = true) {
  const p = partsAt(ms);
  const time = p.hour + ':' + p.minute;
  return withDate ? p.year + '-' + p.month + '-' + p.day + ' ' + time : time;
}

export function localHourMinute(ms) {
  const p = partsAt(ms);
  return { hour: +p.hour, minute: +p.minute };
}

export function dayLabel(ms) {
  return new Date(ms).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: PLANT.tz });
}

// Short day label for narrow columns: 'Mon 30'
export function shortDayLabel(ms) {
  return new Date(ms).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', timeZone: PLANT.tz });
}

// The period's window: end = the next whole plant hour after the newest reading; start = end - days
export function periodWindow(asOfText, period) {
  const hourStart = parseLocal(asOfText.slice(0, 13) + ':00');
  const end = hourStart + 3600000;
  const start = end - period.days * 86400000;
  return { start, end };
}

export function windowArgs(win) {
  return { start: formatLocal(win.start).replace(' ', 'T'), end: formatLocal(win.end).replace(' ', 'T') };
}

// Numbers: thousands separators, sensible decimals
export function fmt(value, decimals = 0) {
  if (value === null || value === undefined || Number.isNaN(value)) return '-';
  return Number(value).toLocaleString('en-GB', { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
}

// Load a time series for several machines, one request per machine per chunk.
// Returns { times: [ms...], series: { machineId: [value|null ...] } } on a regular grid:
// a time with no reading stays null, so the chart draws a gap (missing data is not zero).
export async function loadSeries(measure, machineIds, win, grain) {
  const step = STEP_MS[grain];
  const times = [];
  for (let t = win.start; t < win.end; t += step) times.push(t);

  // One request per machine per chunk: a chunk holds fewer points than the tool's cap (config router.max_series_points)
  const chunkMs = (PLANT.dashboard.max_series_points - 1) * step;
  const requests = [];
  for (const id of machineIds) {
    for (let from = win.start; from < win.end; from += chunkMs) {
      const to = Math.min(from + chunkMs, win.end);
      const args = { measures: [measure], machines: [id], grain, ...windowArgs({ start: from, end: to }) };
      requests.push(tool('query_measures', args).then(data => ({ id, rows: data.rows, openFrom: data.provenance.open_from })));
    }
  }
  const results = await Promise.all(requests);

  const series = {};
  for (const id of machineIds) series[id] = new Array(times.length).fill(null);
  // The newest 10-minute piece may still be filling in: from here values are "so far" (server decides)
  const open = results.map(r => r.openFrom).find(Boolean);
  const openFrom = open ? parseLocal(open) : null;
  for (const { id, rows } of results) {
    const list = Array.isArray(rows) ? rows : rows.sample;   // never sampled at this size, but be safe
    for (const row of list) {
      const k = Math.round((parseLocal(row.period) - win.start) / step);
      if (k >= 0 && k < times.length && row[measure] !== null) series[id][k] = row[measure];
    }
  }
  return { times, series, openFrom };
}
