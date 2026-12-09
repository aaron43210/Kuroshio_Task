// src/api.js - every call to the tools-api goes through here (via the nginx gateway at /api)
//
// The dashboard uses the SAME tools as the copilot chat, so a number on a chart and a number in
// a chat answer always come from the same code.
// The browser sends no key: the nginx gateway adds the 'web' agent key (services/gateway/nginx.conf.template),
// so no secret is in the JavaScript. A real deployment would put a user login at the gateway as well.

const API_BASE = '/api';

// Error with the server's message and suggestions, so pages can show them in plain words
export class ApiError extends Error {
  constructor(status, message, suggestions) {
    super(message);
    this.status = status;
    this.suggestions = suggestions || [];
  }
}

async function post(path, body) {
  let response;
  // The tools-api limits calls per browser (config api.rate_limit_per_s), so a burst of clicks can give 429:
  // wait 1, 2, then 3 seconds (plus a random part, so retries do not arrive together) and try again. (The chat uses askStream: its 429 is the LLM limit, shown at once.)
  for (let attempt = 0; attempt < 4; attempt++) {
    try {
      response = await fetch(API_BASE + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
    } catch {
      throw new ApiError(0, 'Cannot reach the server. Is `docker compose up` running?');
    }
    if (response.status !== 429) break;
    await new Promise(resolve => setTimeout(resolve, 1000 * (attempt + 1) + Math.random() * 500));
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    // FastAPI puts the reason in "detail": a string, or {error, suggestions}
    const detail = data.detail;
    const message = typeof detail === 'string' ? detail : (detail && detail.error) || 'Request failed';
    throw new ApiError(response.status, message, detail && detail.suggestions);
  }
  return data;
}

// Run one tool by name, e.g. tool('get_alerts', {period: 'last_7_days'})
export function tool(name, args) {
  return post('/tools/' + name, args);
}

// Ask the copilot one question (history = earlier turns [{role, content}]), streamed: onEvent gets
// {type: 'tool'|'delta'|'reset'} while the answer is written. Resolves with the final checked result (the
// same shape as POST /chat); rejects with ApiError like post().
export async function askStream(question, history, onEvent) {
  let response;
  try {
    response = await fetch(API_BASE + '/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question, history }),
    });
  } catch {
    throw new ApiError(0, 'Cannot reach the server. Is `docker compose up` running?');
  }
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const detail = data.detail;
    throw new ApiError(response.status, typeof detail === 'string' ? detail : (detail && detail.error) || 'Request failed');
  }
  // One JSON object per line; a line may arrive in pieces, so keep the unfinished end for the next read
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let rest = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    rest += decoder.decode(value, { stream: true });
    const lines = rest.split('\n');
    rest = lines.pop();
    for (const line of lines) {
      if (!line.trim()) continue;
      const event = JSON.parse(line);
      if (event.type === 'done') return event;
      if (event.type === 'error') throw new ApiError(event.status, event.detail);
      onEvent(event);
    }
  }
  throw new ApiError(0, 'The answer stopped before it was finished. Please ask again.');
}

// Display settings from config (refresh, period buttons, series point cap): GET /dashboard
export async function dashboardSettings() {
  let response;
  try {
    response = await fetch(API_BASE + '/dashboard');
  } catch {
    throw new ApiError(0, 'Cannot reach the server. Is `docker compose up` running?');
  }
  if (!response.ok) throw new ApiError(response.status, 'Could not load the dashboard settings');
  return response.json();
}

// Mark an alert as handled: who looked at it and what they did (a person's action; the copilot never does this)
export function acknowledge(alertId, by, note) {
  return post('/alerts/' + alertId + '/ack', { by, note });
}
