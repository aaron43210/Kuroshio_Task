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
  // All browsers share the 'web' key (20 tool calls a second), so a busy moment gives 429:
  // wait a second and try again, up to 3 times. Chat 429 is the LLM limit: shown at once.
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
    if (response.status !== 429 || path === '/chat') break;
    await new Promise(resolve => setTimeout(resolve, 1000 + Math.random() * 500));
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

// Ask the copilot one question; history is the earlier turns [{role, content}]
export function ask(question, history) {
  return post('/chat', { question, history });
}

// Mark an alert as handled: who looked at it and what they did (a person's action; the copilot never does this)
export function acknowledge(alertId, by, note) {
  return post('/alerts/' + alertId + '/ack', { by, note });
}
