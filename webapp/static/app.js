/* KubePilot front-end: chat stream, history sidebar and Markdown rendering. */

const qs = (selector) => document.querySelector(selector);
const qsa = (selector) => Array.from(document.querySelectorAll(selector));

const dom = {
  messages: qs('#messages'),
  emptyState: qs('#empty-state'),
  input: qs('#input'),
  form: qs('#composer'),
  send: qs('#send'),
  mic: qs('#mic'),
  list: qs('#conversation-list'),
  historyEmpty: qs('#history-empty'),
  historyCount: qs('#history-count'),
  title: qs('#chat-title'),
  sub: qs('#chat-sub'),
  newChat: qs('#new-chat'),
  alertsBtn: qs('#alerts-btn'),
  alertBadge: qs('#alert-badge'),
  toolsBtn: qs('#tools-btn'),
  toolBadge: qs('#tool-badge'),
  drawer: qs('#tools-drawer'),
  drawerScrim: qs('#drawer-scrim'),
  drawerClose: qs('#drawer-close'),
  drawerSub: qs('#drawer-sub'),
  toolsList: qs('#tools-list'),
  alertsDrawer: qs('#alerts-drawer'),
  alertsScrim: qs('#alerts-scrim'),
  alertsClose: qs('#alerts-close'),
  alertsList: qs('#alerts-list'),
  alertsSub: qs('#alerts-sub'),
  alertsOpenChat: qs('#alerts-open-chat'),
  alertsDigest: qs('#alerts-digest'),
  scopeSelect: qs('#scope-select'),
  scopeWrap: qs('#scope-wrap'),
  modelSelect: qs('#model-select'),
  exportBtn: qs('#export-btn'),
  exportHtmlBtn: qs('#export-html-btn'),
  voiceSettingsBtn: qs('#voice-settings-btn'),
  voicePop: qs('#voice-pop'),
  voicePopClose: qs('#voice-pop-close'),
  voiceSelect: qs('#voice-select'),
  voiceSpeed: qs('#voice-speed'),
  voiceSpeedValue: qs('#voice-speed-value'),
  voiceStream: qs('#voice-stream'),
  metaScope: qs('#meta-scope'),
  metaScopeSep: qs('#meta-scope-sep'),
  mcpDot: qs('#mcp-dot'),
  mcpValue: qs('#mcp-value'),
  modelDot: qs('#model-dot'),
  modelValue: qs('#model-value'),
  metaModel: qs('#meta-model'),
  metaConn: qs('#meta-conn'),
  heroModel: qs('#hero-model'),
  toasts: qs('#toasts'),
  sidebar: qs('#sidebar'),
  scrim: qs('#scrim'),
  menuBtn: qs('#menu-btn'),
  sidebarClose: qs('#sidebar-close'),
  archiveToggle: qs('#archive-toggle'),
  archiveCount: qs('#archive-count'),
  archiveDrawer: qs('#archive-drawer'),
  archiveScrim: qs('#archive-scrim'),
  archiveDrawerClose: qs('#archive-drawer-close'),
  archiveDrawerSub: qs('#archive-drawer-sub'),
  archiveList: qs('#archive-list'),
  archiveSearch: qs('#archive-search'),
};

const state = {
  conversationId: null,
  busy: false,
  toolsLoaded: false,
  health: null,
  stream: null,
  voice: { available: false, stt: false, tts: false, voices: [], speed: 1 },
  context: '',
};

const prefs = {
  model: localStorage.getItem('kubepilot_model') || '',
  namespace: localStorage.getItem('kubepilot_namespace') || '',
  context: localStorage.getItem('kubepilot_context') || '',
  voiceId: localStorage.getItem('kubepilot_voiceId') || '',
  speed: Number(localStorage.getItem('kubepilot_speed')) || 1,
  streamSpeech: localStorage.getItem('kubepilot_streamSpeech') === '1',
};

function savePref(key, value) {
  localStorage.setItem(`kubepilot_${key}`, String(value));
  prefs[key] = value;
}

/* ------------------------------------------------------------------ utils */

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char]));
}

function relTime(seconds) {
  const diff = Date.now() / 1000 - seconds;
  if (diff < 60) return 'now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
  if (diff < 604800) return `${Math.floor(diff / 86400)}d`;
  return new Date(seconds * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function formatMsgTime(epochSeconds) {
  const d = new Date(epochSeconds * 1000);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const full = d.toLocaleString(undefined, {
    weekday: 'short', year: 'numeric', month: 'short',
    day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
  return { label: `${hh}:${mm}`, title: full };
}

function toast(message, kind = '') {
  const node = document.createElement('div');
  node.className = `toast ${kind}`.trim();
  node.textContent = message;
  dom.toasts.append(node);
  setTimeout(() => {
    node.style.opacity = '0';
    node.style.transition = 'opacity .3s ease';
    setTimeout(() => node.remove(), 320);
  }, 5200);
}

function nearBottom() {
  const node = dom.messages;
  return node.scrollHeight - node.scrollTop - node.clientHeight < 140;
}

function scrollToBottom() {
  dom.messages.scrollTop = dom.messages.scrollHeight;
}

/* --------------------------------------------------------------- markdown */

function inlineFormat(text) {
  let out = text;
  out = out.replace(/`([^`]+)`/g, (_, code) => `<code>${code}</code>`);
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  out = out.replace(/(^|[\s(])_([^_\n]+)_(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  return out;
}

function splitRow(line) {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((cell) => cell.trim());
}

function renderMarkdown(source) {
  const codeBlocks = [];
  let text = String(source || '');
  text = text.replace(/```([a-zA-Z0-9_+-]*)[ \t]*\n?([\s\S]*?)```/g, (_, lang, code) => {
    codeBlocks.push(code.replace(/\n$/, ''));
    return `@@CODEBLOCK${codeBlocks.length - 1}@@`;
  });

  const lines = escapeHtml(text).split('\n');
  const out = [];
  let listType = null;
  let index = 0;

  const closeList = () => {
    if (listType) { out.push(`</${listType}>`); listType = null; }
  };
  const openList = (type) => {
    if (listType !== type) { closeList(); out.push(`<${type}>`); listType = type; }
  };
  const placeholder = (line) => line.trim().match(/^@@CODEBLOCK(\d+)@@$/);

  while (index < lines.length) {
    const line = lines[index];

    if (!line.trim()) { closeList(); index += 1; continue; }

    const code = placeholder(line);
    if (code) {
      closeList();
      out.push(`<pre><code>${escapeHtml(codeBlocks[Number(code[1])] || '')}</code></pre>`);
      index += 1;
      continue;
    }

    if (/\|/.test(line) && index + 1 < lines.length
        && /^\s*\|?[\s:|-]*-[\s:|-]*\|?[\s:|-]*$/.test(lines[index + 1] || '')) {
      closeList();
      const header = splitRow(line);
      let cursor = index + 2;
      const rows = [];
      while (cursor < lines.length && /\|/.test(lines[cursor]) && lines[cursor].trim()) {
        rows.push(splitRow(lines[cursor]));
        cursor += 1;
      }
      out.push('<div class="table-wrap"><table><thead><tr>'
        + header.map((cell) => `<th>${inlineFormat(cell)}</th>`).join('')
        + '</tr></thead><tbody>'
        + rows.map((row) => '<tr>' + row.map((cell) => `<td>${inlineFormat(cell)}</td>`).join('') + '</tr>').join('')
        + '</tbody></table></div>');
      index = cursor;
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      closeList();
      const level = Math.min(heading[1].length + 2, 6);
      out.push(`<h${level}>${inlineFormat(heading[2])}</h${level}>`);
      index += 1;
      continue;
    }

    if (/^\s*(---+|\*\*\*+|___+)\s*$/.test(line)) {
      closeList();
      out.push('<hr />');
      index += 1;
      continue;
    }

    if (/^\s*&gt;\s?/.test(line)) {
      closeList();
      const quote = [];
      while (index < lines.length && /^\s*&gt;\s?/.test(lines[index])) {
        quote.push(lines[index].replace(/^\s*&gt;\s?/, ''));
        index += 1;
      }
      out.push(`<blockquote>${inlineFormat(quote.join(' '))}</blockquote>`);
      continue;
    }

    const bullet = line.match(/^\s*[-*+]\s+(.*)$/);
    if (bullet) {
      openList('ul');
      out.push(`<li>${inlineFormat(bullet[1])}</li>`);
      index += 1;
      continue;
    }

    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (numbered) {
      openList('ol');
      out.push(`<li>${inlineFormat(numbered[1])}</li>`);
      index += 1;
      continue;
    }

    closeList();
    const paragraph = [line];
    index += 1;
    while (index < lines.length && lines[index].trim()
        && !/^\s*([-*+]\s|\d+[.)]\s|#{1,6}\s|&gt;|---)/.test(lines[index])
        && !placeholder(lines[index])) {
      paragraph.push(lines[index]);
      index += 1;
    }
    out.push(`<p>${inlineFormat(paragraph.join(' '))}</p>`);
  }

  closeList();
  return out.join('').replace(/@@CODEBLOCK(\d+)@@/g,
    (_, id) => `<pre><code>${escapeHtml(codeBlocks[Number(id)] || '')}</code></pre>`);
}

/* ------------------------------------------------------------ step/trace */

const CHEVRON = '<svg class="trace-chevron" viewBox="0 0 24 24" width="13" height="13">'
  + '<path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2" '
  + 'stroke-linecap="round" stroke-linejoin="round"/></svg>';

function formatArgs(args) {
  const entries = Object.entries(args || {});
  if (!entries.length) return '<span class="arg-chip">no arguments</span>';
  return entries.map(([key, value]) => {
    const shown = typeof value === 'string' ? value : JSON.stringify(value);
    const clipped = shown.length > 48 ? `${shown.slice(0, 45)}…` : shown;
    return `<span class="arg-chip"><b>${escapeHtml(key)}</b>: ${escapeHtml(clipped)}</span>`;
  }).join('');
}

function stepNode(step) {
  const item = document.createElement('li');
  item.className = `step ${step.status || 'running'}`;
  item.dataset.stepId = String(step.id);
  const failed = step.status === 'error' || step.status === 'denied';
  const result = step.result || '';
  const size = result.length > 1024 ? `${(result.length / 1024).toFixed(1)} KB` : `${result.length} B`;
  const timeLabel = step.status === 'running'
    ? 'running'
    : step.status === 'denied' ? 'denied' : `${step.duration_ms || 0} ms`;
  item.innerHTML = `
    <div class="step-marker"><span class="step-dot"></span></div>
    <div class="step-body">
      <div class="step-top">
        <span class="step-tool">${escapeHtml(step.tool || 'tool')}</span>
        <span class="step-time">${timeLabel}</span>
      </div>
      <div class="step-args">${formatArgs(step.args)}</div>
      ${result ? `<details class="step-result">
          <summary>${step.status === 'denied' ? 'Denied' : failed ? 'Error' : 'Result'} · ${size}</summary>
          <pre>${escapeHtml(result)}</pre>
        </details>` : ''}
    </div>`;
  return item;
}

function createTrace({ collapsed = false } = {}) {
  const trace = document.createElement('div');
  trace.className = `trace${collapsed ? ' collapsed' : ''}`;
  trace.innerHTML = `
    <button type="button" class="trace-head">
      <span class="trace-pulse"></span>
      <span class="trace-title">Processing</span>
      <span class="trace-count"></span>
      <span class="trace-status">working…</span>
      ${CHEVRON}
    </button>
    <ol class="step-list"></ol>`;
  trace.querySelector('.trace-head').addEventListener('click', () => {
    trace.classList.toggle('collapsed');
  });
  return trace;
}

function traceInteractions(scope) {
  scope.querySelectorAll('.trace-head').forEach((head) => {
    head.addEventListener('click', () => head.closest('.trace').classList.toggle('collapsed'));
  });
}

/* -------------------------------------------------------------- follow-ups */

function followupPrompts(question, steps, answer) {
  const pods = new Set();
  const namespaces = new Set();
  (steps || []).forEach((step) => {
    const args = step.args || {};
    ['pod', 'pod_name', 'name'].forEach((key) => {
      const value = args[key];
      if (typeof value === 'string' && value && !value.startsWith('<') && value.length < 80) {
        pods.add(value);
      }
    });
    if (typeof args.namespace === 'string' && args.namespace) namespaces.add(args.namespace);
  });

  const prompts = [];
  const pod = Array.from(pods)[0];
  const namespace = Array.from(namespaces)[0];
  if (pod) {
    prompts.push(`Show me the logs for pod ${pod}`);
    prompts.push(`Why does ${pod} keep restarting?`);
  }
  if (namespace) {
    prompts.push(`Diagnose namespace ${namespace}`);
  }
  prompts.push(
    'Give me a health summary of my cluster',
    'Are any pods crash-looping right now?',
    'Show pods stuck in Pending',
  );

  const seen = new Set();
  const normalizedQuestion = String(question || '').trim().toLowerCase();
  return prompts.filter((prompt) => {
    if (prompt.toLowerCase() === normalizedQuestion) return false;
    if (seen.has(prompt)) return false;
    seen.add(prompt);
    return true;
  }).slice(0, 3);
}

function renderFollowups(body, prompts) {
  if (!prompts || !prompts.length) return;
  const row = document.createElement('div');
  row.className = 'followups';
  prompts.forEach((prompt) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'followup';
    button.textContent = prompt;
    button.addEventListener('click', () => sendMessage(prompt));
    row.append(button);
  });
  body.append(row);
}

/* --------------------------------------------------------------- messages */

function hideEmptyState() {
  if (dom.emptyState && !dom.emptyState.hidden) {
    dom.emptyState.hidden = true;
  }
}

function showEmptyState() {
  dom.emptyState.hidden = false;
  if (state.stream) state.stream.innerHTML = '';
}

function ensureStream() {
  if (!state.stream) {
    state.stream = document.createElement('div');
    state.stream.className = 'messages-inner';
    dom.messages.append(state.stream);
  }
  return state.stream;
}

function appendUserMessage(text, epochSeconds) {
  hideEmptyState();
  const wrap = document.createElement('div');
  wrap.className = 'msg user';

  const body = document.createElement('div');
  body.className = 'user-body';

  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.textContent = text;

  const ts = formatMsgTime(epochSeconds || Date.now() / 1000);
  const time = document.createElement('div');
  time.className = 'msg-time';
  time.textContent = ts.label;
  time.title = ts.title;

  body.append(bubble, time);
  wrap.append(body);
  ensureStream().append(wrap);
  scrollToBottom();
}

function staticAssistantMessage(content, steps, epochSeconds) {
  const wrap = document.createElement('div');
  wrap.className = 'msg assistant';

  const avatar = document.createElement('div');
  avatar.className = 'avatar';
  avatar.textContent = 'K';

  const body = document.createElement('div');
  body.className = 'assistant-body';

  if (steps && steps.length) {
    const trace = createTrace({ collapsed: true });
    const list = trace.querySelector('.step-list');
    steps.forEach((step) => list.append(stepNode(step)));
    trace.classList.add(steps.some((step) => step.status === 'error') ? 'failed' : 'done');
    trace.querySelector('.trace-status').textContent = `${steps.length} tool${steps.length === 1 ? '' : 's'}`;
    trace.querySelector('.trace-count').textContent = '· completed';
    body.append(trace);
  }

  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.innerHTML = renderMarkdown(content || '');
  body.append(bubble);
  addSpeakButton(body, content);

  const ts = formatMsgTime(epochSeconds || Date.now() / 1000);
  const time = document.createElement('div');
  time.className = 'msg-time';
  time.textContent = ts.label;
  time.title = ts.title;
  body.append(time);

  wrap.append(avatar, body);
  ensureStream().append(wrap);
}

function createStreamingAssistant(question) {
  hideEmptyState();
  const wrap = document.createElement('div');
  wrap.className = 'msg assistant';

  const avatar = document.createElement('div');
  avatar.className = 'avatar';
  avatar.textContent = 'K';

  const body = document.createElement('div');
  body.className = 'assistant-body';

  const bubble = document.createElement('div');
  bubble.className = 'bubble plain';
  bubble.hidden = true;

  const thinking = document.createElement('div');
  thinking.className = 'thinking';
  thinking.innerHTML = '<span class="bars"><i></i><i></i><i></i><i></i></span>'
    + '<span class="thinking-text">Connecting…</span>';

  const time = document.createElement('div');
  time.className = 'msg-time';
  const nowTs = formatMsgTime(Date.now() / 1000);
  time.textContent = nowTs.label;
  time.title = nowTs.title;

  body.append(bubble, thinking);
  wrap.append(avatar, body);
  ensureStream().append(wrap);
  scrollToBottom();

  let trace = null;
  const steps = new Map();
  let finished = false;
  let statusText = thinking.querySelector('.thinking-text');

  const api = {
    setStatus(text) {
      if (finished || !statusText) return;
      statusText.textContent = text;
    },
    setText(raw) {
      if (finished) return;
      bubble.hidden = !raw;
      bubble.textContent = raw;
      if (nearBottom()) scrollToBottom();
    },
    upsertStep(step) {
      if (finished) return;
      steps.set(step.id, step);
      if (!trace) {
        trace = createTrace();
        body.insertBefore(trace, bubble);
      }
      const list = trace.querySelector('.step-list');
      const existing = list.querySelector(`[data-step-id="${step.id}"]`);
      const node = stepNode(step);
      if (existing) existing.replaceWith(node);
      else list.append(node);

      const failed = Array.from(steps.values()).some((entry) => entry.status === 'error');
      trace.querySelector('.trace-count').textContent = `· ${steps.size} tool${steps.size === 1 ? '' : 's'}`;
      trace.querySelector('.trace-status').textContent =
        step.status === 'running' ? 'running…' : failed ? 'errors' : 'working…';
      if (nearBottom()) scrollToBottom();
    },
    showError(message) {
      const note = document.createElement('div');
      note.className = 'error-note';
      note.innerHTML = `<span>⚠</span><span>${escapeHtml(message)}</span>`;
      body.append(note);
      scrollToBottom();
    },
    requestApproval(step, token) {
      if (finished) return;
      const card = document.createElement('div');
      card.className = 'confirm-card';
      card.innerHTML = `
        <div class="confirm-head"><span>⚠</span> Approval required</div>
        <p>KubePilot wants to run <code>${escapeHtml(step.tool || 'tool')}</code>,
          which changes cluster state.</p>
        <div class="confirm-args">${formatArgs(step.args)}</div>
        <div class="confirm-actions">
          <button type="button" class="approve-btn">Approve</button>
          <button type="button" class="deny-btn">Deny</button>
        </div>`;
      body.append(card);
      scrollToBottom();
      const decide = async (approved) => {
        card.querySelectorAll('button').forEach((button) => { button.disabled = true; });
        card.classList.add(approved ? 'approved' : 'denied');
        try {
          const response = await fetch('/api/chat/confirm', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token, approved }),
          });
          const actions = card.querySelector('.confirm-actions');
          if (!response.ok) {
            if (actions) actions.textContent = 'Expired';
            return;
          }
          if (actions) actions.textContent = approved ? 'Approved — running…' : 'Denied — not executed.';
        } catch {
          const actions = card.querySelector('.confirm-actions');
          if (actions) actions.textContent = 'Expired';
          toast('Could not send the approval.', 'err');
        }
      };
      card.querySelector('.approve-btn').addEventListener('click', () => decide(true));
      card.querySelector('.deny-btn').addEventListener('click', () => decide(false));
    },
    finish(raw, done) {
      if (finished) return;
      finished = true;
      if (thinking.isConnected) thinking.remove();
      const content = (raw || '').trim();
      if (content) {
        bubble.hidden = false;
        bubble.classList.remove('plain');
        bubble.innerHTML = renderMarkdown(content);
      } else if (!body.querySelector('.error-note')) {
        bubble.hidden = false;
        bubble.classList.remove('plain');
        bubble.textContent = 'No answer was produced. Try rephrasing the question.';
      }
      if (trace) {
        const failed = Array.from(steps.values()).some((entry) => entry.status === 'error');
        trace.classList.add(failed ? 'failed' : 'done');
        trace.querySelector('.trace-status').textContent =
          failed ? `${steps.size} tool${steps.size === 1 ? '' : 's'} · issues` : 'done';
      }
      addSpeakButton(body, content);
      // Update timestamp with the server-authoritative created_at if available,
      // then append the time element so it sits after speak button / followups.
      if (done && done.message && done.message.created_at) {
        const ts = formatMsgTime(done.message.created_at);
        time.textContent = ts.label;
        time.title = ts.title;
      }
      body.append(time);
      flushStreamSpeech();
      renderFollowups(body, followupPrompts(question, Array.from(steps.values()), content));
      if (done && done.error) api.showError(done.error);
      if (done && done.message) wrap.dataset.messageId = String(done.message.id);
      if (nearBottom()) scrollToBottom();
    },
  };
  return api;
}

/* ------------------------------------------------------------------- voice */

const SPEAKER_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">'
  + '<path d="M4 9v6h4l5 4V5L8 9H4z" fill="none" stroke="currentColor" stroke-width="1.8" '
  + 'stroke-linejoin="round"/><path d="M16.5 8.5a5 5 0 010 7M19 6a8.5 8.5 0 010 12" '
  + 'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';

const audioState = { audio: null, button: null, url: null };
const streamSpeech = { queue: [], playing: false, buffer: '', audio: null, url: null, epoch: 0 };

function voiceRequest() {
  const body = { speed: prefs.speed };
  if (prefs.voiceId) body.voice_id = prefs.voiceId;
  return body;
}

async function ttsFetchUrl(text) {
  const response = await fetch('/api/voice/speak', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, ...voiceRequest() }),
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(detail.error || `Voice failed with HTTP ${response.status}`);
  }
  return URL.createObjectURL(await response.blob());
}

function resetStreamSpeech() {
  streamSpeech.epoch += 1;
  streamSpeech.queue = [];
  streamSpeech.buffer = '';
  if (streamSpeech.audio) {
    try { streamSpeech.audio.pause(); } catch { /* already stopped */ }
    streamSpeech.audio.src = '';
    streamSpeech.audio = null;
  }
  if (streamSpeech.url) {
    URL.revokeObjectURL(streamSpeech.url);
    streamSpeech.url = null;
  }
}

async function playStreamSpeech() {
  if (streamSpeech.playing) return;
  const text = streamSpeech.queue.shift();
  if (!text) return;
  streamSpeech.playing = true;
  const epoch = streamSpeech.epoch;
  try {
    const url = await ttsFetchUrl(text);
    if (epoch !== streamSpeech.epoch) {
      URL.revokeObjectURL(url);
      return;
    }
    streamSpeech.url = url;
    const audio = new Audio(url);
    streamSpeech.audio = audio;
    await audio.play();
    await new Promise((resolve) => {
      audio.onended = resolve;
      audio.onerror = resolve;
    });
  } catch {
    /* skip this sentence and keep going */
  } finally {
    streamSpeech.playing = false;
    if (streamSpeech.url) URL.revokeObjectURL(streamSpeech.url);
    streamSpeech.url = null;
    streamSpeech.audio = null;
    if (streamSpeech.queue.length) playStreamSpeech();
  }
}

function feedStreamSpeech(chunk) {
  if (!prefs.streamSpeech || !state.voice.tts) return;
  streamSpeech.buffer += chunk;
  let cut;
  while ((cut = streamSpeech.buffer.search(/[.!?…](\s|$)/)) >= 0) {
    const sentence = speakable(streamSpeech.buffer.slice(0, cut + 1));
    streamSpeech.buffer = streamSpeech.buffer.slice(cut + 2);
    if (sentence.length > 12) streamSpeech.queue.push(sentence);
  }
  if (streamSpeech.buffer.length > 220) {
    const text = speakable(streamSpeech.buffer);
    streamSpeech.buffer = '';
    if (text) streamSpeech.queue.push(text);
  }
  playStreamSpeech();
}

function flushStreamSpeech() {
  if (!prefs.streamSpeech || !state.voice.tts) {
    streamSpeech.buffer = '';
    return;
  }
  const rest = speakable(streamSpeech.buffer);
  streamSpeech.buffer = '';
  if (rest.length > 3) streamSpeech.queue.push(rest);
  playStreamSpeech();
}

/* Strip markdown so the synthesiser does not read fences, asterisks or pipes. */
function speakable(source) {
  return String(source || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]*)`/g, '$1')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^\s{0,3}#{1,6}\s+/gm, '')
    .replace(/^\s*[-*+]\s+/gm, '')
    .replace(/^\s*\d+[.)]\s+/gm, '')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/[*_]{1,2}([^*_]+)[*_]{1,2}/g, '$1')
    .replace(/^\s*&gt;\s?/gm, '')
    .replace(/\|/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function stopSpeech() {
  resetStreamSpeech();
  const { audio, button, url } = audioState;
  audioState.audio = null;
  audioState.button = null;
  audioState.url = null;
  if (audio) {
    try { audio.pause(); } catch { /* already stopped */ }
    audio.src = '';
  }
  if (url) URL.revokeObjectURL(url);
  if (button) button.classList.remove('speaking');
}

function addSpeakButton(body, content) {
  const text = speakable(content || '');
  if (!text) return;
  const row = document.createElement('div');
  row.className = 'msg-actions';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'speak-btn';
  button.title = 'Read aloud';
  button.setAttribute('aria-label', 'Read answer aloud');
  button.innerHTML = SPEAKER_SVG;
  button.hidden = !state.voice.tts;
  button.addEventListener('click', () => speak(text, button));
  row.append(button);
  body.append(row);
}

async function speak(text, button) {
  if (!state.voice.tts) {
    toast('Voice output is disabled. Set ELEVENLABS_API_KEY in webapp/.env.', 'err');
    return;
  }
  if (audioState.button === button) { stopSpeech(); return; }
  stopSpeech();
  button.classList.add('speaking');
  button.disabled = true;
  audioState.button = button;
  try {
    const url = await ttsFetchUrl(text);
    const audio = new Audio(url);
    audioState.audio = audio;
    audioState.url = url;
    audio.onended = stopSpeech;
    audio.onerror = () => { stopSpeech(); toast('Could not play the audio.', 'err'); };
    await audio.play();
  } catch (error) {
    stopSpeech();
    toast(error.message || 'Voice playback failed', 'err');
  } finally {
    button.disabled = false;
  }
}

const recorder = { media: null, chunks: [], stream: null, timer: null };

function setRecording(on) {
  dom.mic.classList.toggle('recording', on);
  dom.mic.title = on ? 'Stop recording' : 'Ask by voice';
  dom.mic.setAttribute('aria-label', on ? 'Stop voice input' : 'Start voice input');
}

async function toggleMic() {
  if (dom.mic.classList.contains('transcribing')) return;
  if (recorder.media && recorder.media.state === 'recording') {
    recorder.media.stop();
    return;
  }
  if (!state.voice.stt) {
    toast('Voice input is disabled. Set ELEVENLABS_API_KEY in webapp/.env.', 'err');
    return;
  }
  if (state.busy) { toast('Wait for the current answer to finish.'); return; }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
    toast('This browser does not support voice recording.', 'err');
    return;
  }

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const media = new MediaRecorder(stream);
    recorder.chunks = [];
    recorder.stream = stream;
    recorder.media = media;
    media.ondataavailable = (event) => {
      if (event.data && event.data.size) recorder.chunks.push(event.data);
    };
    media.onstop = finishRecording;
    media.start();
    setRecording(true);
    toast('Listening… click the mic again to stop.');
    recorder.timer = setTimeout(() => {
      if (recorder.media && recorder.media.state === 'recording') recorder.media.stop();
    }, 60000);
  } catch (error) {
    setRecording(false);
    const message = error && error.name === 'NotAllowedError'
      ? 'Microphone permission denied.'
      : `Could not start recording: ${(error && error.message) || error}`;
    toast(message, 'err');
  }
}

async function finishRecording() {
  const chunks = recorder.chunks.slice();
  const stream = recorder.stream;
  const type = (recorder.media && recorder.media.mimeType) || 'audio/webm';
  clearTimeout(recorder.timer);
  recorder.timer = null;
  recorder.media = null;
  recorder.stream = null;
  recorder.chunks = [];
  if (stream) stream.getTracks().forEach((track) => track.stop());
  setRecording(false);

  if (!chunks.length) { toast('No audio was captured.', 'err'); return; }

  dom.mic.classList.add('transcribing');
  try {
    const response = await fetch('/api/voice/transcribe', {
      method: 'POST',
      headers: { 'Content-Type': type },
      body: new Blob(chunks, { type }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `Transcription failed with HTTP ${response.status}`);
    }
    const text = (data.text || '').trim();
    if (!text) { toast('No speech detected — try again.'); return; }
    dom.input.value = text;
    autoGrow();
    await sendMessage(text);
  } catch (error) {
    toast(error.message || 'Transcription failed', 'err');
  } finally {
    dom.mic.classList.remove('transcribing');
  }
}

/* ------------------------------------------------------------------- chat */

function setBusy(busy) {
  state.busy = busy;
  dom.send.disabled = busy;
  dom.input.placeholder = busy
    ? 'Working on it — the model is thinking…'
    : 'Ask about pods, nodes, deployments, events…';
}

async function sendMessage(text) {
  if (state.busy) return;
  const message = (text || '').trim();
  if (!message) return;
  stopSpeech();

  appendUserMessage(message);
  dom.input.value = '';
  autoGrow();
  setBusy(true);
  resetStreamSpeech();
  const assistant = createStreamingAssistant(message);
  let raw = '';

  try {
    const response = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message,
        conversation_id: state.conversationId,
        model: prefs.model || undefined,
        namespace: prefs.namespace || undefined,
        context: prefs.context || undefined,
      }),
    });

    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.error || `Request failed with HTTP ${response.status}`);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (!line) continue;

        let event;
        try { event = JSON.parse(line); } catch { continue; }

        if (event.type === 'token') {
          raw += event.text;
          assistant.setText(raw);
          feedStreamSpeech(event.text);
        } else if (event.type === 'reset') {
          raw = '';
          assistant.setText('');
          resetStreamSpeech();
        } else if (event.type === 'confirm') {
          assistant.setStatus('Waiting for your approval…');
          assistant.requestApproval(event.step, event.token);
        } else if (event.type === 'status') {
          assistant.setStatus(event.text);
        } else if (event.type === 'step') {
          assistant.upsertStep(event.step);
        } else if (event.type === 'error') {
          assistant.showError(event.message);
        } else if (event.type === 'meta') {
          state.conversationId = event.conversation_id;
          if (event.title && dom.title.textContent !== event.title) {
            dom.title.textContent = event.title;
          }
        } else if (event.type === 'final') {
          raw = event.content || raw;
        } else if (event.type === 'done') {
          assistant.finish(raw, event);
        }
      }
    }
    assistant.finish(raw);
  } catch (error) {
    assistant.showError(error.message || String(error));
    assistant.finish(raw);
    toast(error.message || 'Request failed', 'err');
  } finally {
    setBusy(false);
    dom.input.focus();
    refreshConversations();
  }
}

/* -------------------------------------------------------------- history UI */

async function refreshConversations() {
  try {
    const response = await fetch('/api/conversations');
    if (!response.ok) return;
    const data = await response.json();
    renderConversations(data.conversations || []);
  } catch {
    /* sidebar is non-critical */
  }
}

function renderConversations(items) {
  dom.list.querySelectorAll('.history-item').forEach((node) => node.remove());
  dom.historyCount.textContent = items.length ? String(items.length) : '';
  dom.historyEmpty.hidden = items.length > 0;

  items.forEach((item) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'history-item' + (item.id === state.conversationId ? ' active' : '');
    button.dataset.id = item.id;
    button.innerHTML = `
      <svg viewBox="0 0 24 24" width="14" height="14" style="flex-shrink:0;opacity:.6">
        <path d="M4 6h16M4 12h10M4 18h13" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
      </svg>
      <span class="h-title">${escapeHtml(item.title || 'Untitled')}</span>
      <span class="h-time">${relTime(item.updated_at)}</span>
      <button class="h-del" title="Delete conversation" aria-label="Delete conversation">
        <svg viewBox="0 0 24 24" width="13" height="13">
          <path d="M5 7h14M9 7V5h6v2M7 7l1 12h8l1-12" fill="none" stroke="currentColor"
            stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </button>`;

    button.addEventListener('click', (event) => {
      const del = event.target.closest('.h-del');
      if (del) {
        event.stopPropagation();
        removeConversation(item.id, item.title);
        return;
      }
      openConversation(item.id);
    });

    dom.list.append(button);
  });
}

async function openConversation(id) {
  if (state.busy) { toast('Wait for the current answer to finish.'); return; }
  try {
    const response = await fetch(`/api/conversations/${id}`);
    if (!response.ok) throw new Error('Conversation not found');
    const data = await response.json();
    state.conversationId = data.id;
    dom.title.textContent = data.title || 'Chat';
    dom.sub.textContent = `${(data.messages || []).length} messages · saved locally`;
    if (dom.exportHtmlBtn) dom.exportHtmlBtn.style.display = '';
    ensureStream().innerHTML = '';
    dom.emptyState.hidden = true;

    (data.messages || []).forEach((message) => {
      if (message.role === 'user') appendUserMessage(message.content, message.created_at);
      else staticAssistantMessage(message.content, message.steps, message.created_at);
    });
    traceInteractions(dom.messages);
    markActive(id);
    scrollToBottom();
    closeSidebar();
  } catch (error) {
    toast(error.message, 'err');
  }
}

async function removeConversation(id, title) {
  if (!window.confirm(`Delete “${title || 'this chat'}”?`)) return;
  try {
    await fetch(`/api/conversations/${id}`, { method: 'DELETE' });
    if (state.conversationId === id) newChat();
    refreshConversations();
    toast('Conversation deleted');
  } catch {
    toast('Could not delete the conversation', 'err');
  }
}

function markActive(id) {
  dom.list.querySelectorAll('.history-item').forEach((node) => {
    node.classList.toggle('active', node.dataset.id === id);
  });
}

function newChat() {
  stopSpeech();
  state.conversationId = null;
  dom.title.textContent = 'New chat';
  dom.sub.textContent = 'Live Kubernetes answers from your local MCP server';
  ensureStream().innerHTML = '';
  showEmptyState();
  markActive(null);
  dom.input.value = '';
  autoGrow();
  dom.input.focus();
  closeSidebar();
}

/* ------------------------------------------------------------------ health */

async function loadHealth() {
  try {
    const response = await fetch('/api/health');
    const data = await response.json();
    state.health = data;

    const mcpOk = data.mcp && data.mcp.connected;
    dom.mcpDot.className = `dot ${mcpOk ? 'on' : 'off'}`;
    dom.mcpValue.textContent = mcpOk ? `${data.mcp.tool_count} tools` : 'offline';
    dom.metaConn.textContent = mcpOk ? 'MCP connected' : 'MCP offline';

    const ollama = data.ollama || {};
    dom.modelDot.className = `dot ${ollama.available ? 'on' : 'warn'}`;
    dom.modelValue.textContent = ollama.model || 'unknown';
    dom.metaModel.textContent = ollama.model || 'model';
    dom.heroModel.textContent = ollama.model || 'your model';
    if (mcpOk) dom.toolBadge.textContent = String(data.mcp.tool_count);

    state.voice = data.voice || { available: false, stt: false, tts: false };
    dom.mic.hidden = !state.voice.stt;
    qsa('.speak-btn').forEach((button) => { button.hidden = !state.voice.tts; });
    populateVoices();

    if (!mcpOk) {
      toast(`MCP server unreachable at ${data.mcp.url}. Start server.py in SSE mode.`, 'err');
    } else if (!ollama.available) {
      toast(`Model “${ollama.model}” not found in Ollama. Run: ollama pull ${ollama.model}`, 'err');
    }
  } catch {
    dom.mcpDot.className = 'dot off';
    dom.mcpValue.textContent = 'error';
    dom.metaConn.textContent = 'backend unreachable';
  }
}

/* ---------------------------------------------------------- model and scope */

async function loadModels() {
  try {
    const response = await fetch('/api/models');
    if (!response.ok) return;
    const data = await response.json();
    const models = data.models || [];
    dom.modelSelect.innerHTML = '';
    models.forEach((name) => {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      dom.modelSelect.append(option);
    });
    if (!models.length) return;
    const chosen = models.includes(prefs.model) ? prefs.model : (data.current || models[0]);
    dom.modelSelect.value = chosen;
    prefs.model = chosen;
  } catch {
    /* the picker simply stays empty */
  }
}

async function loadScope() {
  try {
    const response = await fetch('/api/cluster/info');
    if (!response.ok) throw new Error('scope unavailable');
    const data = await response.json();
    state.context = data.context || '';
    prefs.context = state.context;
    dom.scopeSelect.innerHTML = '<option value="">all</option>';
    (data.namespaces || []).forEach((namespace) => {
      const option = document.createElement('option');
      option.value = namespace;
      option.textContent = namespace;
      dom.scopeSelect.append(option);
    });
    if (prefs.namespace && (data.namespaces || []).includes(prefs.namespace)) {
      dom.scopeSelect.value = prefs.namespace;
    } else {
      prefs.namespace = '';
      dom.scopeSelect.value = '';
    }
    dom.scopeWrap.title = data.context
      ? `Namespace scope · context ${data.context}`
      : 'Namespace scope';
    if (data.error) dom.scopeWrap.title = data.error;
    updateScopeMeta();
  } catch {
    dom.scopeWrap.title = 'MCP/kubectl unavailable — namespace scope disabled';
  }
}

function updateScopeMeta() {
  const parts = [];
  if (prefs.namespace) parts.push(`ns: ${prefs.namespace}`);
  if (state.context) parts.push(state.context);
  dom.metaScope.textContent = parts.join(' · ');
  dom.metaScope.hidden = !parts.length;
  dom.metaScopeSep.hidden = !parts.length;
}

/* ------------------------------------------------------------ voice prefs */

function populateVoices() {
  const voices = state.voice.voices || [];
  dom.voiceSelect.innerHTML = '';
  voices.forEach((voice) => {
    const option = document.createElement('option');
    option.value = voice.id;
    option.textContent = voice.name;
    dom.voiceSelect.append(option);
  });
  const known = voices.some((voice) => voice.id === prefs.voiceId);
  const chosen = known ? prefs.voiceId : (state.voice.voice_id || (voices[0] || {}).id || '');
  prefs.voiceId = chosen;
  if (chosen) dom.voiceSelect.value = chosen;

  const speed = Number(prefs.speed) || Number(state.voice.speed) || 1;
  prefs.speed = speed;
  dom.voiceSpeed.value = String(speed);
  dom.voiceSpeedValue.textContent = `${speed.toFixed(2).replace(/\.?0+$/, '')}×`;
  dom.voiceStream.checked = prefs.streamSpeech;
  dom.voiceSettingsBtn.hidden = !state.voice.tts;
}

function toggleVoicePop(force) {
  const open = force !== undefined ? force : dom.voicePop.hidden;
  dom.voicePop.hidden = !open;
}

/* ---------------------------------------------------------------- export */

function exportChat() {
  if (!state.conversationId) {
    toast('Open or start a chat before exporting.');
    return;
  }
  const link = document.createElement('a');
  link.href = `/api/conversations/${state.conversationId}/export`;
  link.download = '';
  document.body.append(link);
  link.click();
  link.remove();
}

function exportChatHtml() {
  if (!state.conversationId) {
    toast('Open or start a chat before exporting.');
    return;
  }
  const link = document.createElement('a');
  link.href = `/api/conversations/${state.conversationId}/export?format=html`;
  link.download = '';
  document.body.append(link);
  link.click();
  link.remove();
}

/* --------------------------------------------------------------- archive */

async function openArchive() {
  dom.archiveDrawer.hidden = false;
  dom.archiveScrim.hidden = false;
  dom.archiveSearch.value = '';
  await loadArchive('');
}

function closeArchive() {
  dom.archiveDrawer.hidden = true;
  dom.archiveScrim.hidden = true;
}

async function loadArchive(q) {
  dom.archiveList.innerHTML = '<div class="history-empty">Loading archive…</div>';
  try {
    const url = `/api/archive${q ? `?q=${encodeURIComponent(q)}` : ''}`;
    const response = await fetch(url);
    if (!response.ok) throw new Error('Archive unavailable');
    const data = await response.json();
    const items = data.conversations || [];
    dom.archiveDrawerSub.textContent = items.length
      ? `${items.length} archived chat${items.length === 1 ? '' : 's'}${q ? ` matching "${q}"` : ''}`
      : q ? `No archived chats match "${q}"` : 'No archived chats yet — chats older than 15 days are archived automatically.';
    dom.archiveCount.textContent = items.length ? String(items.length) : '';
    dom.archiveList.innerHTML = '';
    if (!items.length) {
      dom.archiveList.innerHTML = '<div class="history-empty">Nothing here yet.</div>';
      return;
    }
    items.forEach((item) => {
      const card = document.createElement('div');
      card.className = 'archive-card';
      const archivedDate = item.archived_at
        ? new Date(item.archived_at * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
        : '—';
      const updatedDate = new Date(item.updated_at * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
      card.innerHTML = `
        <div class="archive-card-title">${escapeHtml(item.title || 'Untitled')}</div>
        <div class="archive-card-meta">
          <span>Last active: ${updatedDate}</span>
          <span>Archived: ${archivedDate}</span>
          <span>${item.message_count || 0} messages</span>
        </div>
        <div class="archive-card-actions">
          <button class="alert-btn primary arc-open" data-id="${item.id}">Open</button>
          <button class="alert-btn arc-restore" data-id="${item.id}">Restore</button>
          <button class="alert-btn arc-export-md" data-id="${item.id}">↓ MD</button>
          <button class="alert-btn arc-export-html" data-id="${item.id}">↓ HTML</button>
        </div>`;
      card.querySelector('.arc-open').addEventListener('click', async () => {
        closeArchive();
        await openConversation(item.id);
      });
      card.querySelector('.arc-restore').addEventListener('click', async () => {
        await restoreConversation(item.id, item.title);
        await loadArchive(dom.archiveSearch.value.trim());
        refreshConversations();
      });
      card.querySelector('.arc-export-md').addEventListener('click', () => {
        const link = document.createElement('a');
        link.href = `/api/conversations/${item.id}/export`;
        link.download = '';
        document.body.append(link); link.click(); link.remove();
      });
      card.querySelector('.arc-export-html').addEventListener('click', () => {
        const link = document.createElement('a');
        link.href = `/api/conversations/${item.id}/export?format=html`;
        link.download = '';
        document.body.append(link); link.click(); link.remove();
      });
      dom.archiveList.append(card);
    });
  } catch (error) {
    dom.archiveList.innerHTML = `<div class="error-note"><span>⚠</span><span>${escapeHtml(error.message)}</span></div>`;
  }
}

async function archiveCurrentConversation() {
  if (!state.conversationId) { toast('No active conversation to archive.'); return; }
  try {
    const response = await fetch(`/api/conversations/${state.conversationId}/archive`, { method: 'POST' });
    if (!response.ok) throw new Error('Archive failed');
    toast('Conversation archived');
    newChat();
    refreshConversations();
    refreshArchiveCount();
  } catch (error) {
    toast(error.message || 'Could not archive', 'err');
  }
}

async function restoreConversation(id, title) {
  try {
    const response = await fetch(`/api/conversations/${id}/unarchive`, { method: 'POST' });
    if (!response.ok) throw new Error('Restore failed');
    toast(`"${title || 'Chat'}" restored to history`);
  } catch (error) {
    toast(error.message || 'Could not restore', 'err');
  }
}

async function refreshArchiveCount() {
  try {
    const response = await fetch('/api/archive');
    if (!response.ok) return;
    const data = await response.json();
    const count = (data.conversations || []).length;
    dom.archiveCount.textContent = count ? String(count) : '';
  } catch { /* non-critical */ }
}

/* ------------------------------------------------------------------- tools */

async function openTools() {
  dom.drawer.hidden = false;
  dom.drawerScrim.hidden = false;
  if (!state.toolsLoaded) await loadTools();
}

function closeTools() {
  dom.drawer.hidden = true;
  dom.drawerScrim.hidden = true;
}

async function loadTools() {
  dom.toolsList.innerHTML = '<div class="history-empty">Loading tools from the MCP server…</div>';
  try {
    const response = await fetch('/api/tools');
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'MCP server unavailable');
    const tools = data.tools || [];
    state.toolsLoaded = true;
    dom.drawerSub.textContent = `${tools.length} tools available from your Kubernetes MCP server`;
    dom.toolBadge.textContent = String(tools.length);
    dom.toolsList.innerHTML = '';

    tools.forEach((tool) => {
      const card = document.createElement('div');
      card.className = 'tool-card';
      const required = new Set(tool.required || []);
      const args = Object.keys(tool.properties || {}).map((name) => {
        const kind = (tool.properties[name] || {}).type || 'string';
        return `<span class="arg-chip"><b>${escapeHtml(name)}</b>:${escapeHtml(kind)}${required.has(name) ? '' : '?'}</span>`;
      }).join('');
      card.innerHTML = `
        <h3>${escapeHtml(tool.name)}</h3>
        <p>${escapeHtml(tool.description || 'No description provided.')}</p>
        <div class="args">${args || '<span class="arg-chip">no arguments</span>'}</div>
        <details><summary>Input schema</summary><pre>${escapeHtml(JSON.stringify(tool.schema || {}, null, 2))}</pre></details>`;
      dom.toolsList.append(card);
    });
  } catch (error) {
    dom.drawerSub.textContent = 'MCP server unavailable';
    dom.toolsList.innerHTML = `<div class="error-note"><span>⚠</span><span>${escapeHtml(error.message)}</span></div>`;
  }
}

/* ---------------------------------------------------------------- sidebar */

function openSidebar() {
  dom.sidebar.classList.add('open');
  dom.scrim.hidden = false;
}

function closeSidebar() {
  dom.sidebar.classList.remove('open');
  dom.scrim.hidden = true;
}

/* ------------------------------------------------------------------ events */

function autoGrow() {
  dom.input.style.height = 'auto';
  dom.input.style.height = `${Math.min(dom.input.scrollHeight, 180)}px`;
  dom.send.disabled = state.busy || !dom.input.value.trim();
}

dom.form.addEventListener('submit', (event) => {
  event.preventDefault();
  sendMessage(dom.input.value);
});

dom.input.addEventListener('input', autoGrow);
dom.input.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendMessage(dom.input.value);
  }
});

qsa('.suggestion').forEach((button) => {
  button.addEventListener('click', () => sendMessage(button.dataset.prompt || button.textContent));
});

dom.mic.addEventListener('click', toggleMic);

dom.newChat.addEventListener('click', newChat);
dom.toolsBtn.addEventListener('click', openTools);
dom.alertsBtn.addEventListener('click', openAlerts);
dom.drawerClose.addEventListener('click', closeTools);
dom.drawerScrim.addEventListener('click', closeTools);
dom.menuBtn.addEventListener('click', openSidebar);
dom.sidebarClose.addEventListener('click', closeSidebar);
dom.scrim.addEventListener('click', closeSidebar);

dom.mcpValue.parentElement.addEventListener('click', () => {
  const health = state.health;
  if (!health) return;
  toast(health.mcp.connected
    ? `MCP ${health.mcp.url} · ${health.mcp.tool_count} tools`
    : `MCP ${health.mcp.url} unreachable: ${health.mcp.error || 'no response'}`,
    health.mcp.connected ? 'ok' : 'err');
});

dom.modelValue.parentElement.addEventListener('click', () => {
  const ollama = state.health && state.health.ollama;
  if (!ollama) return;
  toast(`${ollama.url} · ${ollama.model}${ollama.available ? '' : ' (not pulled)'}`);
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    closeTools();
    closeAlerts();
    toggleVoicePop(false);
    closeSidebar();
    stopSpeech();
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    newChat();
  }
});

/* -------------------------------------------------------------- watcher alerts */

const LAST_ALERT_KEY = 'kubepilot_last_alert_id';

function lastAlertId() {
  const raw = localStorage.getItem(LAST_ALERT_KEY);
  const n = raw ? Number(raw) : 0;
  return Number.isFinite(n) ? n : 0;
}

function setLastAlertId(id) {
  localStorage.setItem(LAST_ALERT_KEY, String(id));
}

async function pollWatcherAlerts() {
  try {
    const response = await fetch('/api/watcher/events?limit=50');
    if (!response.ok) return;
    const data = await response.json();
    const events = data.events || [];
    if (!events.length) {
      dom.alertBadge.textContent = '0';
      return;
    }
    const newest = events[0].id;
    const previous = lastAlertId();
    const fresh = events.filter((e) => e.id > previous);
    if (fresh.length && previous !== 0) {
      fresh.slice().reverse().forEach((e) => {
        toast(`New unhealthy pod: ${e.namespace}/${e.pod} (${e.reason})`, 'err');
      });
      refreshConversations();
    }
    if (previous === 0) {
      // First load: don't toast, just seed the cursors.
      setLastAlertId(newest);
      if (!localStorage.getItem('kubepilot_opened_alert_id')) {
        localStorage.setItem('kubepilot_opened_alert_id', String(newest));
      }
      dom.alertBadge.textContent = '0';
      return;
    }
    // Badge shows count of alerts newer than what the user has opened.
    const opened = Number(localStorage.getItem('kubepilot_opened_alert_id') || 0);
    const badgeCount = events.filter((e) => e.id > opened).length;
    dom.alertBadge.textContent = String(badgeCount);
    if (fresh.length) setLastAlertId(newest);
  } catch {
    /* non-critical */
  }
}

function severityOf(event) {
  return ['critical', 'warning', 'info'].includes(event.severity) ? event.severity : 'warning';
}

function alertCard(event, muted) {
  const severity = severityOf(event);
  const card = document.createElement('div');
  card.className = `alert-card sev-${severity}`;
  card.innerHTML = `
    <div class="alert-top">
      <span class="sev-chip sev-${severity}">${severity}</span>
      <span class="alert-reason">${escapeHtml(event.reason || 'unhealthy')}</span>
      <span class="alert-time">${relTime(event.last_seen)}</span>
    </div>
    <div class="alert-pod">${escapeHtml(event.namespace)}/${escapeHtml(event.pod)}</div>
    <div class="alert-meta">container ${escapeHtml(event.container || '—')} · restarts ${event.restart_count || 0}${
      event.seen_count > 1 ? ` · seen ${event.seen_count}×` : ''}${muted ? ' · muted' : ''}</div>
    <div class="alert-actions"></div>`;

  const actions = card.querySelector('.alert-actions');
  const investigate = document.createElement('button');
  investigate.type = 'button';
  investigate.className = 'alert-btn primary';
  investigate.textContent = 'Investigate';
  investigate.addEventListener('click', () => investigateAlert(event));
  actions.append(investigate);

  const mute = document.createElement('button');
  mute.type = 'button';
  mute.className = 'alert-btn';
  mute.textContent = muted ? 'Unmute' : 'Mute 4h';
  mute.addEventListener('click', () => (muted ? unmuteAlert(event) : muteAlert(event)));
  actions.append(mute);
  return card;
}

function renderAlerts(events, mutes) {
  const mutedKeys = new Set(mutes.map((mute) => `${mute.namespace}/${mute.pod}`));
  const critical = events.filter((event) => severityOf(event) === 'critical').length;
  dom.alertsSub.textContent = events.length
    ? `${events.length} alert${events.length === 1 ? '' : 's'} · ${critical} critical · ${mutes.length} muted`
    : 'No alerts recorded yet.';
  dom.alertsList.innerHTML = '';
  if (!events.length) {
    dom.alertsList.innerHTML = '<div class="history-empty">Nothing unhealthy has been detected.</div>';
    return;
  }
  events.forEach((event) => {
    dom.alertsList.append(alertCard(event, mutedKeys.has(`${event.namespace}/${event.pod}`)));
  });
}

async function loadAlerts() {
  dom.alertsList.innerHTML = '<div class="history-empty">Loading alerts…</div>';
  try {
    const [eventsRes, mutesRes] = await Promise.all([
      fetch('/api/watcher/events?limit=100'),
      fetch('/api/watcher/mute'),
    ]);
    const events = eventsRes.ok ? ((await eventsRes.json()).events || []) : [];
    const mutes = mutesRes.ok ? ((await mutesRes.json()).mutes || []) : [];
    renderAlerts(events, mutes);
  } catch (error) {
    dom.alertsSub.textContent = 'Alerts unavailable';
    dom.alertsList.innerHTML = `<div class="error-note"><span>⚠</span><span>${escapeHtml(error.message)}</span></div>`;
  }
}

async function openAlerts() {
  dom.alertsDrawer.hidden = false;
  dom.alertsScrim.hidden = false;
  dom.alertBadge.textContent = '0';
  localStorage.setItem('kubepilot_opened_alert_id', String(lastAlertId()));
  await loadAlerts();
}

function closeAlerts() {
  dom.alertsDrawer.hidden = true;
  dom.alertsScrim.hidden = true;
}

async function openAlertsChat() {
  try {
    const response = await fetch('/api/watcher/conversation');
    if (!response.ok) throw new Error('Could not load alerts');
    const conv = await response.json();
    closeAlerts();
    await openConversation(conv.id);
  } catch (error) {
    toast(error.message || 'Could not open alerts', 'err');
  }
}

function investigateAlert(event) {
  closeAlerts();
  newChat();
  const target = `${event.namespace}/${event.pod}`;
  const container = event.container ? ` (container ${event.container})` : '';
  const prompt = `Investigate ${target}${container}: it reports ${event.reason || 'an unhealthy state'} `
    + 'with restarts. Explain the root cause using events and logs.';
  setTimeout(() => sendMessage(prompt), 60);
}

async function muteAlert(event) {
  try {
    const response = await fetch('/api/watcher/mute', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        namespace: event.namespace,
        pod: event.pod,
        reason: event.reason,
        hours: 4,
      }),
    });
    if (!response.ok) throw new Error('Mute failed');
    toast(`Muted ${event.namespace}/${event.pod} for 4 hours`);
    await loadAlerts();
  } catch (error) {
    toast(error.message || 'Could not mute this alert', 'err');
  }
}

async function unmuteAlert(event) {
  try {
    const query = `namespace=${encodeURIComponent(event.namespace)}&pod=${encodeURIComponent(event.pod)}`;
    const response = await fetch(`/api/watcher/mute?${query}`, { method: 'DELETE' });
    if (!response.ok) throw new Error('Unmute failed');
    toast(`Unmuted ${event.namespace}/${event.pod}`);
    await loadAlerts();
  } catch (error) {
    toast(error.message || 'Could not unmute this alert', 'err');
  }
}

async function runDigestNow() {
  dom.alertsDigest.disabled = true;
  dom.alertsDigest.textContent = 'Building digest…';
  try {
    const response = await fetch('/api/digest/run', { method: 'POST' });
    const data = await response.json();
    if (!data.ok) throw new Error(data.error || 'Digest failed');
    toast('Cluster digest added to the “Cluster digest” chat');
    refreshConversations();
  } catch (error) {
    toast(error.message || 'Could not build the digest', 'err');
  } finally {
    dom.alertsDigest.disabled = false;
    dom.alertsDigest.textContent = 'Run digest now';
  }
}

/* ------------------------------------------------------- settings wiring */

dom.exportBtn.addEventListener('click', exportChat);
dom.exportHtmlBtn.addEventListener('click', exportChatHtml);
dom.alertsClose.addEventListener('click', closeAlerts);
dom.alertsScrim.addEventListener('click', closeAlerts);
dom.alertsOpenChat.addEventListener('click', openAlertsChat);
dom.alertsDigest.addEventListener('click', runDigestNow);
dom.archiveToggle.addEventListener('click', openArchive);
dom.archiveDrawerClose.addEventListener('click', closeArchive);
dom.archiveScrim.addEventListener('click', closeArchive);

let archiveSearchTimer = null;
dom.archiveSearch.addEventListener('input', () => {
  clearTimeout(archiveSearchTimer);
  archiveSearchTimer = setTimeout(() => loadArchive(dom.archiveSearch.value.trim()), 320);
});

dom.modelSelect.addEventListener('change', () => {
  savePref('model', dom.modelSelect.value);
  toast(`Model: ${dom.modelSelect.value}`);
});

dom.scopeSelect.addEventListener('change', () => {
  savePref('namespace', dom.scopeSelect.value);
  updateScopeMeta();
  toast(dom.scopeSelect.value
    ? `Answers will default to namespace “${dom.scopeSelect.value}”`
    : 'Answers will consider all namespaces');
});

dom.voiceSettingsBtn.addEventListener('click', (event) => {
  event.stopPropagation();
  toggleVoicePop();
});
dom.voicePopClose.addEventListener('click', () => toggleVoicePop(false));

dom.voiceSelect.addEventListener('change', () => {
  savePref('voiceId', dom.voiceSelect.value);
});

dom.voiceSpeed.addEventListener('input', () => {
  const speed = Number(dom.voiceSpeed.value) || 1;
  prefs.speed = speed;
  localStorage.setItem('kubepilot_speed', String(speed));
  dom.voiceSpeedValue.textContent = `${speed.toFixed(2).replace(/\.?0+$/, '')}×`;
});

dom.voiceStream.addEventListener('change', () => {
  prefs.streamSpeech = dom.voiceStream.checked;
  localStorage.setItem('kubepilot_streamSpeech', prefs.streamSpeech ? '1' : '0');
});

document.addEventListener('click', (event) => {
  if (dom.voicePop.hidden) return;
  if (dom.voicePop.contains(event.target) || dom.voiceSettingsBtn.contains(event.target)) return;
  toggleVoicePop(false);
});

/* -------------------------------------------------------------------- boot */

autoGrow();
ensureStream();
refreshConversations();
refreshArchiveCount();
loadHealth();
loadModels();
loadScope();
setInterval(loadHealth, 45000);
pollWatcherAlerts();
setInterval(pollWatcherAlerts, 30000);

// Deep link: /?c=<conversation-id> opens that chat directly.
const deepLink = new URLSearchParams(window.location.search).get('c');
if (deepLink) openConversation(deepLink);
