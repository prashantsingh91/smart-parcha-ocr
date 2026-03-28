const API = '/api';

async function postJson(path, body) {
  const r = await fetch(`${API}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const text = await r.text();
  let data;
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    throw new Error(r.ok ? 'Invalid response from server' : `Server error ${r.status}: ${text.slice(0, 200)}`);
  }
  if (!r.ok) {
    const d = data.detail;
    const msg = typeof d === 'string' ? d : Array.isArray(d) ? d.map((x) => x.msg || x.loc?.join('.')).join(', ') : JSON.stringify(data);
    throw new Error(msg || `Request failed ${r.status}`);
  }
  return data;
}

function wsBaseUrl() {
  const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
  return `${proto}://${window.location.host}${API}`
}

export function connectLiveWs(sessionId, { onInit, onFields, onSkipped, onError } = {}) {
  const url = `${wsBaseUrl()}/ws/live?session_id=${encodeURIComponent(sessionId)}`
  const ws = new WebSocket(url)

  ws.onmessage = (evt) => {
    try {
      const msg = JSON.parse(evt.data)
      if (msg.type === 'init') onInit?.(msg)
      else if (msg.type === 'frame_ack') onSkipped?.(msg)
      else if (msg.type === 'fields_update') onFields?.(msg)
      else if (msg.type === 'skipped') onSkipped?.(msg)
      else if (msg.type === 'error') onError?.(msg)
    } catch (_) {}
  }

  return {
    ws,
    pageStart(pageId) {
      ws.send(JSON.stringify({ type: 'page_start', page_id: String(pageId) }))
    },
    sendFrame({ pageId, seq, mime, dataBase64 }) {
      ws.send(
        JSON.stringify({
          type: 'frame',
          page_id: String(pageId),
          seq,
          mime,
          data_base64: dataBase64,
        })
      )
    },
    clear() {
      ws.send(JSON.stringify({ type: 'clear' }))
    },
    close() {
      try {
        ws.close()
      } catch (_) {}
    },
  }
}

export function ingestFrame(sessionId, base64Png) {
  return postJson('/ingest-frame', {
    frame: base64Png,
    session_id: sessionId,
    timestamp: new Date().toISOString(),
  });
}

export function subscribeState(sessionId, onState) {
  const url = `${API}/state?session_id=${encodeURIComponent(sessionId)}`;
  const es = new EventSource(url);
  es.onmessage = (e) => {
    try {
      const state = JSON.parse(e.data);
      onState(state);
    } catch (_) {}
  };
  es.onerror = () => {};
  return () => es.close();
}

export function fetchState(sessionId) {
  return fetch(`${API}/state/json?session_id=${encodeURIComponent(sessionId)}`)
    .then((r) => (r.ok ? r.json() : r.text().then((t) => Promise.reject(new Error(t || `Status ${r.status}`)))));
}

export function fetchControl(sessionId) {
  return fetch(`${API}/control?session_id=${encodeURIComponent(sessionId)}`)
    .then((r) => (r.ok ? r.json() : r.text().then((t) => Promise.reject(new Error(t || `Status ${r.status}`)))));
}

export function stopOcr(sessionId) {
  return postJson('/control/stop', { session_id: sessionId });
}

export function resumeOcr(sessionId) {
  return postJson('/control/resume', { session_id: sessionId });
}

export function clearSession(sessionId) {
  return postJson('/control/clear', { session_id: sessionId });
}

/**
 * End consultation: send final page(s) as base64 image/PDF. Server runs OCR and returns filled fields.
 * @param {string} sessionId
 * @param {Array<{ page_id: string, data_base64: string, mime?: string }>} pages - at least one page
 * @returns {Promise<{ status: string, state?: object, detail?: string }>}
 */
export function endConsultation(sessionId, pages) {
  return postJson('/consultations/end', { session_id: sessionId, pages });
}
