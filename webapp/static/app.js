/* KubePilot front-end: chat stream, history sidebar and Markdown rendering. */

const qs = (selector) => document.querySelector(selector);
const qsa = (selector) => Array.from(document.querySelectorAll(selector));

const dom = {
  messages: qs('#messages'),
  emptyState: qs('#empty-state'),
  input: qs('#input'),
  form: qs('#composer'),
  send: qs('#send'),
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
};

const state = {
  conversationId: null,
  busy: false,
  toolsLoaded: false,
  health: null,
  stream: null,
};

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
  const failed = step.status === 'error';
  const result = step.result || '';
  const size = result.length > 1024 ? `${(result.length / 1024).toFixed(1)} KB` : `${result.length} B`;
  item.innerHTML = `
    <div class="step-marker"><span class="step-dot"></span></div>
    <div class="step-body">
      <div class="step-top">
        <span class="step-tool">${escapeHtml(step.tool || 'tool')}</span>
        <span class="step-time">${step.status === 'running' ? 'running' : `${step.duration_ms || 0} ms`}</span>
      </div>
      <div class="step-args">${formatArgs(step.args)}</div>
      ${result ? `<details class="step-result">
          <summary>${failed ? 'Error' : 'Result'} · ${size}</summary>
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

function appendUserMessage(text) {
  hideEmptyState();
  const wrap = document.createElement('div');
  wrap.className = 'msg user';
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.textContent = text;
  wrap.append(bubble);
  ensureStream().append(wrap);
  scrollToBottom();
}

function staticAssistantMessage(content, steps) {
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

  wrap.append(avatar, body);
  ensureStream().append(wrap);
}

function createStreamingAssistant() {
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
      if (done && done.error) api.showError(done.error);
      if (done && done.message) wrap.dataset.messageId = String(done.message.id);
      if (nearBottom()) scrollToBottom();
    },
  };
  return api;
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

  appendUserMessage(message);
  dom.input.value = '';
  autoGrow();
  setBusy(true);
  const assistant = createStreamingAssistant();
  let raw = '';

  try {
    const response = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, conversation_id: state.conversationId }),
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
        } else if (event.type === 'reset') {
          raw = '';
          assistant.setText('');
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
    ensureStream().innerHTML = '';
    dom.emptyState.hidden = true;

    (data.messages || []).forEach((message) => {
      if (message.role === 'user') appendUserMessage(message.content);
      else staticAssistantMessage(message.content, message.steps);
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
    closeSidebar();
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

async function openAlerts() {
  try {
    const response = await fetch('/api/watcher/conversation');
    if (!response.ok) throw new Error('Could not load alerts');
    const conv = await response.json();
    await openConversation(conv.id);
    // Mark all current alerts as seen.
    const evRes = await fetch('/api/watcher/events?limit=50');
    if (evRes.ok) {
      const d = await evRes.json();
      const events = d.events || [];
      if (events.length) {
        localStorage.setItem('kubepilot_opened_alert_id', String(events[0].id));
      }
    }
    dom.alertBadge.textContent = '0';
  } catch (error) {
    toast(error.message || 'Could not open alerts', 'err');
  }
}

/* -------------------------------------------------------------------- boot */

autoGrow();
ensureStream();
refreshConversations();
loadHealth();
setInterval(loadHealth, 45000);
pollWatcherAlerts();
setInterval(pollWatcherAlerts, 30000);

// Deep link: /?c=<conversation-id> opens that chat directly.
const deepLink = new URLSearchParams(window.location.search).get('c');
if (deepLink) openConversation(deepLink);
