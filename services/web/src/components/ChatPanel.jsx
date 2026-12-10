// src/components/ChatPanel.jsx - the copilot on the right: ask in plain words, see which tools answered
//
// Each answer shows "How I got this answer": the tools the copilot ran, with their inputs and time,
// taken from the server's own log (not from the model's words), and whether every number was checked.

import { useEffect, useRef, useState } from 'react';
import { askStream, tool } from '../api.js';
import { machineById } from '../plant.js';
import { Icon } from './ui.jsx';

// Plain names for the tools, so the trace reads as steps, not code
const TOOL_NAMES = {
  describe_data: 'Looked up what data exists',
  get_reference: 'Looked up the standards and limits',
  get_plant_status: 'Checked each machine right now',
  get_energy_cost: 'Calculated energy and cost',
  get_carbon_footprint: 'Calculated the carbon footprint',
  get_alerts: 'Read the alerts',
  get_data_quality: 'Checked the data quality',
  rank_machine_risk: 'Ranked machines by risk',
  estimate_savings: 'Estimated possible savings',
  compare_periods: 'Compared two periods',
  calculate: 'Did the arithmetic',
  get_report: 'Built the report',
  query_measures: 'Read the meter values',
  find_events: 'Searched for events',
  sql_readonly: 'Ran a read-only database query',
  more_tools: 'Asked for more specialised tools',
};

// Starting points for someone who does not know what to ask. Built from the live data (no fixed list):
// the riskiest machine, the most serious alert, the biggest data gap and the biggest saving.
async function loadSuggestions() {
  const [risk, alerts, quality, savings] = await Promise.all([
    tool('rank_machine_risk', {}),
    tool('get_alerts', { period: 'all' }),
    tool('get_data_quality', { period: 'all' }),
    tool('estimate_savings', { period: 'all' }),
  ]);
  const out = [];
  const top = risk.ranking.find(r => r.score > 0);
  if (top) out.push('Why is the ' + machineById(top.machine).name.toLowerCase() + ' the highest risk machine?');

  const rank = { critical: 0, warning: 1, info: 2 };
  const worst = [...alerts.alerts].sort((a, b) => rank[a.severity] - rank[b.severity] || b.from.localeCompare(a.from))
    .find(a => !top || a.machine !== top.machine);
  if (worst) {
    out.push('What does the ' + worst.rule.replace(/_/g, ' ') + ' alert on the ' + machineById(worst.machine).name.toLowerCase() +
      ' on ' + worst.from.slice(0, 10) + ' mean?');
  }

  let gap = null;
  for (const [machine, windows] of Object.entries(quality.missing_windows)) {
    for (const w of windows) if (!gap || w.hours > gap.hours) gap = { machine, ...w };
  }
  if (gap) out.push('Why is ' + machineById(gap.machine).name.toLowerCase() + ' data missing on ' + gap.from.slice(0, 10) + '?');

  const best = [...savings.rows].sort((a, b) => b.annualised_aed - a.annualised_aed)[0];
  if (best && best.annualised_aed > 0) {
    out.push('How much could we save by switching off the ' + machineById(best.machine).name.toLowerCase() + ' when it is idle?');
  }
  return out;
}


export default function ChatPanel() {
  // Open beside the page on a wide screen; on a tablet or phone it would cover the page, so start closed
  const [open, setOpen] = useState(() => window.matchMedia('(min-width: 1101px)').matches);
  const [messages, setMessages] = useState([]);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [suggestions, setSuggestions] = useState([]);
  const [live, setLive] = useState(null);           // the answer being written: {text, steps}
  const bodyRef = useRef(null);

  useEffect(() => {
    loadSuggestions().then(setSuggestions).catch(() => setSuggestions([]));
  }, []);

  useEffect(() => {
    if (bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [messages, busy, live]);

  async function send(question) {
    const q = question.trim();
    if (!q || busy) return;
    // History for the server: earlier questions and answers only (not traces or errors)
    const history = messages.filter(m => !m.error).map(m => ({ role: m.role, content: m.content }));
    setMessages(prev => [...prev, { role: 'user', content: q }]);
    setText('');
    setBusy(true);
    setLive({ text: '', steps: [] });
    try {
      const result = await askStream(q, history, event => {
        if (event.type === 'tool') setLive(prev => ({ ...prev, steps: [...prev.steps, event.tool], wait: 0 }));
        if (event.type === 'delta') setLive(prev => ({ ...prev, text: prev.text + event.text, wait: 0 }));
        if (event.type === 'reset') setLive(prev => ({ ...prev, text: '' }));
        if (event.type === 'wait') setLive(prev => ({ ...prev, wait: event.seconds }));
      });
      // The checked answer replaces the streamed text (they differ only after a number-check rewrite)
      setMessages(prev => [...prev, { role: 'assistant', content: result.answer, tools: result.tools,
        check: result.number_check, ms: result.duration_ms }]);
    } catch (error) {
      let message = error.message;
      if (error.status === 503 && /key/i.test(message)) {
        message = 'The chat is not switched on: add GROQ_API_KEY to the .env file and restart. The dashboard still works without it.';
      }
      setMessages(prev => [...prev, { role: 'assistant', content: message, error: true }]);
    } finally {
      setLive(null);
      setBusy(false);
    }
  }

  function onKey(event) {
    // Enter sends; Shift + Enter starts a new line
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      send(text);
    }
  }

  if (!open) {
    return (
      <aside className="chat closed" aria-label="Copilot chat (closed)">
        <div className="chat-head">
          <button type="button" className="icon-btn" onClick={() => setOpen(true)} title="Open the copilot chat"
            aria-label="Open the copilot chat"><Icon name="chat" /></button>
        </div>
      </aside>
    );
  }

  return (
    <aside className="chat" aria-label="Copilot chat">
      <div className="chat-head">
        <div>
          <div className="chat-title"><Icon name="chat" />Ask a question</div>
          <div className="chat-sub">Answers come only from your meter data</div>
        </div>
        <button type="button" className="icon-btn" onClick={() => setOpen(false)} title="Close"
          aria-label="Close the chat"><Icon name="close" size={14} /></button>
      </div>

      <div className="chat-body" ref={bodyRef} aria-live="polite">
        {messages.length === 0 && (
          <>
            <p className="chat-intro">Ask in your own words, for example about costs, idle time or a machine.{suggestions.length > 0 && ' Or tap one:'}</p>
            <div className="chips">
              {suggestions.map(q => <button key={q} type="button" className="chip" onClick={() => send(q)}>{q}</button>)}
            </div>
          </>
        )}

        {messages.map((m, k) => (m.role === 'user'
          ? <div key={k} className="msg user">{m.content}</div>
          : (
            <div key={k} className={'msg bot' + (m.error ? ' error' : '')}>
              <RichText text={m.content} />
              {m.tools && <Trace tools={m.tools} check={m.check} />}
            </div>
          )))}

        {busy && live && live.text && (
          <div className="msg bot"><RichText text={live.text} /><div className="typing">Checking the numbers...</div></div>
        )}
        {busy && !(live && live.text) && (
          <div className="typing">
            {live && live.wait ? 'The AI is busy for a moment: waiting about ' + live.wait + ' s, then continuing...'
              : live && live.steps.length ? (TOOL_NAMES[live.steps[live.steps.length - 1]] || 'Reading your data') + '...'
              : 'Working on it: reading your data...'}
          </div>
        )}
      </div>

      <form className="chat-form" onSubmit={e => { e.preventDefault(); send(text); }}>
        <textarea className="chat-input" rows={1} maxLength={2000} value={text} placeholder="Type a question..."
          onChange={e => setText(e.target.value)} onKeyDown={onKey} aria-label="Your question" />
        <button type="submit" className="btn primary" disabled={busy || !text.trim()} aria-label="Send">
          <Icon name="send" size={14} />
        </button>
      </form>
    </aside>
  );
}

function Trace({ tools, check }) {
  const checkText = {
    pass: 'Every number was matched to the data.',
    retried: 'Every number was matched to the data (after one correction).',
    warning: 'Some numbers could not be matched to the data: treat them with care.',
  };
  return (
    <details className="trace">
      <summary>How I got this answer ({tools.length} step{tools.length === 1 ? '' : 's'})</summary>
      {tools.length === 0 && <div className="trace-step">No data was needed for this answer.</div>}
      {tools.map((t, k) => (
        <div key={k} className="trace-step">
          <div><strong>{k + 1}. {TOOL_NAMES[t.tool] || t.tool}</strong> {t.ok ? '' : '(refused: ' + t.error + ')'}
            {t.tool === 'calculate' && t.ok && <span>: {t.result.expression} = {t.result.result}</span>}</div>
          <code>{t.tool}({JSON.stringify(t.input)}) - {t.ms} ms</code>
        </div>
      ))}
      <div className={'check badge ' + (check === 'warning' ? 'warning' : 'good')}>{checkText[check] || check}</div>
    </details>
  );
}

// Light formatting of the answer: **bold**, "- " list lines and Markdown tables (drawn as a real table);
// everything else is plain text (no HTML injection)
function inline(text) {
  return text.split(/(\*\*[^*]+\*\*)/g).map((p, j) => (
    p.startsWith('**') && p.endsWith('**') ? <strong key={j}>{p.slice(2, -2)}</strong> : <span key={j}>{p}</span>));
}

function cells(line) {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
}

function RichText({ text }) {
  const lines = text.split('\n');
  const out = [];
  for (let k = 0; k < lines.length; k++) {
    const line = lines[k];
    // A table: a "| a | b |" line followed by a "|---|---|" line, then its rows
    if (/^\s*\|.*\|\s*$/.test(line) && k + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[k + 1])) {
      const head = cells(line);
      const rows = [];
      k += 2;
      while (k < lines.length && /^\s*\|.*\|\s*$/.test(lines[k])) rows.push(cells(lines[k++]));
      k--;
      out.push(
        <div key={'t' + k} className="chat-table-wrap">
          <table className="chat-table">
            <thead><tr>{head.map((h, j) => <th key={j}>{inline(h)}</th>)}</tr></thead>
            <tbody>{rows.map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j}>{inline(c)}</td>)}</tr>)}</tbody>
          </table>
        </div>);
      continue;
    }
    const isItem = /^\s*[-*]\s+/.test(line);
    const body = isItem ? line.replace(/^\s*[-*]\s+/, '') : line;
    out.push(<div key={k} style={isItem ? { paddingLeft: 12, textIndent: -10 } : undefined}>{isItem ? '- ' : ''}{inline(body)}{line === '' ? ' ' : ''}</div>);
  }
  return <>{out}</>;
}
