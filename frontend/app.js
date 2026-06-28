// frontend/app.js — Übermensch Frontend (v12 — Word Limit + Cost Estimation)

const API = '';
let supabaseClient = null;
let listenersBound = false;
let isInitialized = false;
let authMode = 'signin'; // 'signin' | 'signup'
let pendingConfirm = null; // { resolve }
const _artifactStore = {}; // { viewerId: { files, activeIndex } }

// Configure marked.js
if (typeof marked !== 'undefined') {
  marked.setOptions({ breaks: true, gfm: true });
}

// Active background streams: { chatId: { reader, fullText, metaResult, done } }
const _activeStreams = {};

let state = {
  chatId: null,
  chats: {},
  projects: {},
  defaults: [],
  pendingImages: [],
  pendingFiles: [],
  searchTimeout: null,
  routerSearchTimeout: null,
  moveChatId: null,
  session: null,
  user: null,
  offlineMode: false,
};

const DEFAULT_ROUTER_MODEL = { id: 'google/gemma-4-31b-it', name: 'Google: Gemma 4 31B' };

// ─── API helpers ───
async function api(method, path, body) {
  const headers = { 'Content-Type': 'application/json' };
  if (state.session?.access_token) {
    headers['Authorization'] = `Bearer ${state.session.access_token}`;
  }
  const opts = { method, headers };
  if (body) opts.body = JSON.stringify(body);
  const r = await fetch(API + path, opts);
  if (r.status === 401) {
    state.session = null;
    state.user = null;
    showAuthScreen();
    throw new Error('Session expired. Please sign in again.');
  }
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t);
  }
  return r.json();
}

// ─── Supabase Auth ───
async function initAuth() {
  try {
    const config = await fetch('/api/config').then(r => r.json());
    if (config.auth_enabled && config.supabase_url && config.supabase_anon_key) {
      supabaseClient = supabase.createClient(config.supabase_url, config.supabase_anon_key);
      const { data: { session } } = await supabaseClient.auth.getSession();
      if (session) {
        state.session = session;
        state.user = session.user;
        hideAuthScreen();
        isInitialized = true;
        await init();
      } else {
        showAuthScreen();
      }
      supabaseClient.auth.onAuthStateChange(async (event, session) => {
        state.session = session;
        state.user = session?.user ?? null;
        if (event === 'TOKEN_REFRESHED') return;
        if (event === 'SIGNED_IN' || event === 'INITIAL_SESSION') {
          if (session) {
            hideAuthScreen();
            if (!isInitialized) {
              isInitialized = true;
              await init();
            }
          }
        } else if (event === 'SIGNED_OUT') {
          isInitialized = false;
          resetAppState();
          showAuthScreen();
        }
      });
    } else {
      await init();
    }
  } catch (e) {
    console.error('Auth init failed:', e);
    await init();
  }
}

function showAuthScreen() {
  document.getElementById('auth-screen').classList.remove('hidden');
  document.getElementById('sign-out-btn').classList.add('hidden');
}

function hideAuthScreen() {
  document.getElementById('auth-screen').classList.add('hidden');
  document.getElementById('sign-out-btn').classList.remove('hidden');
}

function setAuthMessage(msg, isError = true) {
  const el = document.getElementById('auth-message');
  el.textContent = msg;
  el.className = 'auth-message' + (isError ? ' error' : ' success');
  el.classList.remove('hidden');
}

function clearAuthMessage() {
  document.getElementById('auth-message').classList.add('hidden');
}

function setAuthMode(mode) {
  authMode = mode;
  clearAuthMessage();
  const signInBtn = document.getElementById('sign-in-btn');
  const signUpBtn = document.getElementById('sign-up-btn');
  const signupFields = document.getElementById('signup-fields');
  const confirmField = document.getElementById('signup-confirm-field');
  const subtitle = document.getElementById('auth-subtitle');
  const toggle = document.getElementById('toggle-auth-mode');

  if (mode === 'signup') {
    signInBtn.classList.add('hidden');
    signUpBtn.classList.remove('hidden');
    signupFields.classList.add('visible');
    confirmField.classList.add('visible');
    subtitle.textContent = 'Create your account';
    toggle.textContent = 'Sign in';
    document.getElementById('auth-password').autocomplete = 'new-password';
  } else {
    signInBtn.classList.remove('hidden');
    signUpBtn.classList.add('hidden');
    signupFields.classList.remove('visible');
    confirmField.classList.remove('visible');
    subtitle.textContent = 'Sign in to continue';
    toggle.textContent = 'Sign up';
    document.getElementById('auth-password').autocomplete = 'current-password';
  }
}

async function handleSignIn() {
  clearAuthMessage();
  const email = document.getElementById('auth-email').value.trim();
  const password = document.getElementById('auth-password').value;
  if (!email || !password) return setAuthMessage('Email and password required.');
  document.getElementById('sign-in-btn').disabled = true;
  try {
    const { error } = await supabaseClient.auth.signInWithPassword({ email, password });
    if (error) setAuthMessage(error.message);
  } finally {
    document.getElementById('sign-in-btn').disabled = false;
  }
}

async function handleSignUp() {
  clearAuthMessage();
  const name = document.getElementById('auth-name').value.trim();
  const email = document.getElementById('auth-email').value.trim();
  const password = document.getElementById('auth-password').value;
  const confirm = document.getElementById('auth-confirm-password').value;
  const month = document.getElementById('dob-month').value;
  const day = document.getElementById('dob-day').value;
  const year = document.getElementById('dob-year').value;

  if (!name) return setAuthMessage('Name is required.');
  if (!email) return setAuthMessage('Email is required.');
  if (!password) return setAuthMessage('Password is required.');
  if (password.length < 6) return setAuthMessage('Password must be at least 6 characters.');
  if (password !== confirm) return setAuthMessage('Passwords do not match.');
  if (!month || !day || !year) return setAuthMessage('Date of birth is required.');

  const dob = `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')}`;

  document.getElementById('sign-up-btn').disabled = true;
  try {
    const { error } = await supabaseClient.auth.signUp({
      email,
      password,
      options: {
        data: { full_name: name, date_of_birth: dob },
      },
    });
    if (error) setAuthMessage(error.message);
    else setAuthMessage('Check your email for a confirmation link.', false);
  } finally {
    document.getElementById('sign-up-btn').disabled = false;
  }
}

async function handleGoogleOAuth() {
  clearAuthMessage();
  if (!supabaseClient) return setAuthMessage('Auth not available.');
  document.getElementById('google-oauth-btn').disabled = true;
  try {
    const { error } = await supabaseClient.auth.signInWithOAuth({
      provider: 'google',
      options: { redirectTo: window.location.origin },
    });
    if (error) setAuthMessage(error.message);
  } catch (e) {
    setAuthMessage('Google sign-in failed: ' + e.message);
  } finally {
    document.getElementById('google-oauth-btn').disabled = false;
  }
}

async function signOut() {
  isInitialized = false;
  if (supabaseClient) await supabaseClient.auth.signOut();
  resetAppState();
  showAuthScreen();
}

function resetAppState() {
  state.chatId = null;
  state.chats = {};
  state.projects = {};
  state.session = null;
  state.user = null;
  document.getElementById('messages').querySelectorAll('.message, .loading').forEach(e => e.remove());
  document.getElementById('welcome').classList.remove('hidden');
  document.getElementById('selected-models').innerHTML = '';
  document.getElementById('project-list').innerHTML = '';
  document.getElementById('chat-list').innerHTML = '';
  document.getElementById('chat-title-text').textContent = 'New Chat';
}

// ─── DOB Picker Population ───
function populateDobSelects() {
  const monthSel = document.getElementById('dob-month');
  const daySel = document.getElementById('dob-day');
  const yearSel = document.getElementById('dob-year');

  const months = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  months.forEach((m, i) => {
    const o = document.createElement('option');
    o.value = String(i + 1);
    o.textContent = m;
    monthSel.appendChild(o);
  });

  for (let d = 1; d <= 31; d++) {
    const o = document.createElement('option');
    o.value = String(d);
    o.textContent = d;
    daySel.appendChild(o);
  }

  const currentYear = new Date().getFullYear();
  for (let y = currentYear; y >= currentYear - 120; y--) {
    const o = document.createElement('option');
    o.value = String(y);
    o.textContent = y;
    yearSel.appendChild(o);
  }
}

// ─── Init ───
async function init() {
  setupListeners();
  try {
    const [chats, projects, defaults] = await Promise.all([
      api('GET', '/api/chats'),
      api('GET', '/api/projects'),
      api('GET', '/api/models'),
    ]);
    state.chats = {};
    chats.forEach(c => state.chats[c.id] = c);
    state.projects = {};
    projects.forEach(p => state.projects[p.id] = p);
    state.defaults = defaults;
    state.offlineMode = false;
    renderSidebar();
  } catch (e) {
    state.offlineMode = true;
    console.error('Init failed:', e);
  }
}

// ─── Render Sidebar ───
function renderSidebar() {
  const projList = document.getElementById('project-list');
  const chatList = document.getElementById('chat-list');
  projList.innerHTML = '';
  chatList.innerHTML = '';

  const projChats = {};
  Object.values(state.projects).forEach(p => projChats[p.id] = []);
  const unassigned = [];

  Object.values(state.chats).forEach(c => {
    if (c.project_id && projChats[c.project_id]) {
      projChats[c.project_id].push(c);
    } else {
      unassigned.push(c);
    }
  });

  Object.values(state.projects).forEach(p => {
    const pEl = document.createElement('div');
    pEl.className = 'project-group-wrap';
    pEl.innerHTML = `
      <div class="sidebar-item project-item" data-id="${p.id}">
        <span class="item-title">${esc(p.name)}</span>
        <span class="item-actions">
          <button class="btn-icon btn-del-proj action-btn" data-id="${p.id}" title="Delete">✕</button>
        </span>
      </div>
      <div class="project-chats" id="proj-chats-${p.id}"></div>
    `;
    projList.appendChild(pEl);
    const container = pEl.querySelector('.project-chats');
    (projChats[p.id] || []).forEach(c => container.appendChild(chatItem(c)));
  });

  unassigned.forEach(c => chatList.appendChild(chatItem(c)));
}

function chatItem(c) {
  const el = document.createElement('div');
  el.className = 'sidebar-item chat-item' + (c.id === state.chatId ? ' active' : '');
  el.dataset.id = c.id;
  el.innerHTML = `
    <span class="item-title">${esc(c.title)}</span>
    <span class="item-actions">
      <button class="btn-icon btn-rename-chat action-btn" data-id="${c.id}" title="Rename">✎</button>
      <button class="btn-icon btn-move-chat action-btn" data-id="${c.id}" title="Move">↗</button>
      <button class="btn-icon btn-del-chat action-btn" data-id="${c.id}" title="Delete">✕</button>
    </span>
  `;
  el.addEventListener('click', (e) => {
    if (e.target.closest('.item-actions')) return;
    selectChat(c.id);
  });
  return el;
}

// ─── Select Chat ───
async function selectChat(cid) {
  state.chatId = cid;
  const localChat = state.chats[cid];
  if (localChat?.localOnly) {
    renderSidebar();
    renderModelBar(localChat);
    restoreWordLimit(localChat);
    renderMessages(localChat.messages || []);
    updateChatTitle(localChat.title);
    return;
  }
  try {
    const chat = await api('GET', `/api/chats/${cid}`);
    state.chats[cid] = chat;
    renderSidebar();
    renderModelBar(chat);
    restoreWordLimit(chat);
    renderMessages(chat.messages || []);
    updateChatTitle(chat.title);

    // If there's an active stream for this chat, show streaming indicator
    if (_activeStreams[cid] && !_activeStreams[cid].done) {
      appendStreamingIndicator(cid);
    }
  } catch (e) {
    console.error(e);
  }
}

function updateChatTitle(title) {
  document.getElementById('chat-title-text').textContent = title || 'New Chat';
}

// ─── Inline Chat Title Editing ───
function startEditChatTitle() {
  if (!state.chatId) return;
  const chat = state.chats[state.chatId];
  if (!chat) return;

  const titleEl = document.getElementById('chat-title-text');
  const input = document.createElement('input');
  input.className = 'chat-title-input';
  input.value = chat.title || '';
  input.maxLength = 100;

  titleEl.replaceWith(input);
  input.focus();
  input.select();

  const finish = async () => {
    const newTitle = input.value.trim() || 'New Chat';
    const span = document.createElement('span');
    span.className = 'chat-title-text';
    span.id = 'chat-title-text';
    span.title = 'Click to rename';
    span.textContent = newTitle;
    span.addEventListener('click', startEditChatTitle);
    input.replaceWith(span);

    if (newTitle !== chat.title) {
      chat.title = newTitle;
      if (!chat.localOnly && !state.offlineMode) {
        try { await api('PUT', `/api/chats/${state.chatId}`, { title: newTitle }); } catch (e) { console.error(e); }
      }
      renderSidebar();
    }
  };

  input.addEventListener('blur', finish);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
    if (e.key === 'Escape') { input.value = chat.title || 'New Chat'; input.blur(); }
  });
}

// ─── Inline Sidebar Rename ───
function startRenameChatSidebar(cid) {
  const chat = state.chats[cid];
  if (!chat) return;

  const item = document.querySelector(`.chat-item[data-id="${cid}"]`);
  if (!item) return;

  const titleSpan = item.querySelector('.item-title');
  const input = document.createElement('input');
  input.className = 'item-title-input';
  input.value = chat.title || '';
  input.maxLength = 100;

  titleSpan.replaceWith(input);
  input.focus();
  input.select();

  const finish = async () => {
    const newTitle = input.value.trim() || 'New Chat';
    chat.title = newTitle;
    if (!chat.localOnly && !state.offlineMode) {
      try { await api('PUT', `/api/chats/${cid}`, { title: newTitle }); } catch (e) { console.error(e); }
    }
    renderSidebar();
    if (cid === state.chatId) updateChatTitle(newTitle);
  };

  input.addEventListener('blur', finish);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
    if (e.key === 'Escape') { input.value = chat.title || 'New Chat'; input.blur(); }
  });
}

// ─── Render Model Bar ───
function renderModelBar(chat) {
  const chips = document.getElementById('selected-models');
  const codeBtn = document.getElementById('code-btn');
  const addBtn = document.getElementById('add-model-btn');

  chips.innerHTML = '';
  const models = chat.selected_models || [];
  models.forEach(m => {
    const isCoder = chat.code_mode && chat.coder_model === m.id;
    const chip = document.createElement('span');
    chip.className = 'model-chip' + (isCoder ? ' is-coder' : '');
    chip.innerHTML = `
      ${isCoder ? '<span class="coder-badge">&lt;/&gt;</span>' : ''}
      <span class="chip-name">${esc(m.name || m.id)}</span>
      <span class="remove-chip" data-id="${m.id}">✕</span>
    `;
    chip.querySelector('.remove-chip').addEventListener('click', () => removeModel(m.id));
    if (chat.code_mode) {
      chip.addEventListener('click', (e) => {
        if (e.target.closest('.remove-chip')) return;
        setCoderModel(m.id);
      });
    }
    chips.appendChild(chip);
  });

  // Hide Add Model when at max (5)
  addBtn.classList.toggle('hidden', models.length >= 5);

  codeBtn.classList.toggle('active', !!chat.code_mode);

  // Hide word limit bar in code mode (it has no effect there)
  const wordLimitBar = document.getElementById('word-limit-bar');
  if (wordLimitBar) wordLimitBar.classList.toggle('hidden', !!chat.code_mode);

  // Refresh cost estimate when models change
  const slider = document.getElementById('word-limit-slider');
  if (slider) updateWordLimitDisplay(parseInt(slider.value));

  // Update router button label
  const routerModel = chat.router_model;
  const routerLabel = document.getElementById('router-btn-label');
  if (routerModel) {
    // Try to find a friendly name from defaults
    const found = state.defaults.find(d => d.id === routerModel);
    routerLabel.textContent = found ? found.name : routerModel.split('/').pop();
  } else {
    routerLabel.textContent = DEFAULT_ROUTER_MODEL.name;
  }
}

// ─── Word Limit ───
function restoreWordLimit(chat) {
  const words = chat.max_words || 500;
  const slider = document.getElementById('word-limit-slider');
  if (slider) {
    slider.value = words;
    updateWordLimitDisplay(words);
  }
}

function updateWordLimitDisplay(words) {
  const tokens = Math.round(words * 1.33);
  document.getElementById('wl-value').textContent = words;
  document.getElementById('wl-tokens').textContent = `~${tokens} tokens`;

  // Calculate estimated cost based on selected models
  const chat = state.chats[state.chatId];
  const costEl = document.getElementById('wl-cost');
  if (!chat || !chat.selected_models?.length) {
    costEl.textContent = '';
    return;
  }
  let totalCost = 0;
  let hasPrice = false;
  const models = chat.selected_models;
  const perModelTokens = Math.ceil(tokens / models.length);
  for (const m of models) {
    const rate = parseFloat(m.pricing_completion);
    if (rate && rate > 0) {
      hasPrice = true;
      totalCost += perModelTokens * rate;
    }
  }
  if (hasPrice) {
    costEl.textContent = totalCost < 0.001 ? `~$${totalCost.toFixed(6)}` : `~$${totalCost.toFixed(4)}`;
  } else {
    costEl.textContent = '';
  }
}

// ─── Render Messages ───
function renderMessages(msgs) {
  const container = document.getElementById('messages');
  const welcome = document.getElementById('welcome');
  if (msgs.length === 0) {
    welcome.classList.remove('hidden');
    container.querySelectorAll('.message, .loading').forEach(e => e.remove());
    return;
  }
  welcome.classList.add('hidden');
  container.querySelectorAll('.message, .loading').forEach(e => e.remove());
  msgs.forEach(m => container.appendChild(createMessageEl(m)));
  container.scrollTop = container.scrollHeight;
}

function createMessageEl(m) {
  const div = document.createElement('div');
  div.className = `message ${m.role}`;
  if (m.id) div.dataset.messageId = m.id;
  const isUser = m.role === 'user';

  let imagesHtml = '';
  if (m.images && m.images.length) {
    imagesHtml = '<div class="message-images">' +
      m.images.map(i => `<img src="${i}" alt="attached">`).join('') + '</div>';
  }

  // Agent activity / reasoning panel (assistant messages only)
  let activityHtml = '';
  if (!isUser && (m.routing_plan || (m.provenance && m.provenance.length) || (m.debate_log && m.debate_log.length))) {
    activityHtml = renderAgentActivity(m);
  }

  // Parse and render content with code artifact detection
  let contentHtml;
  if (!isUser && m.content) {
    contentHtml = renderMessageContent(m.content);
  } else {
    contentHtml = `<div class="message-content">${formatContent(m.content)}</div>`;
  }

  // Action buttons
  let actionsHtml = '';
  if (isUser && m.id) {
    actionsHtml = `
      <div class="message-actions">
        <button class="msg-action-btn msg-edit-btn" data-msg-id="${m.id}" title="Edit">✎</button>
      </div>`;
  } else if (!isUser && m.content) {
    actionsHtml = `
      <div class="message-actions">
        <button class="msg-action-btn msg-copy-btn" title="Copy">⧉</button>
        <button class="msg-action-btn msg-retry-btn" data-msg-id="${m.id || ''}" title="Retry">⟳</button>
      </div>`;
  }

  div.innerHTML = `
    <div class="message-header">
      <div class="avatar ${isUser ? 'user-av' : 'asst-av'}">${isUser ? 'U' : 'Ü'}</div>
      <span class="name">${isUser ? 'You' : 'Übermensch'}</span>
    </div>
    ${activityHtml}
    ${contentHtml}
    ${imagesHtml}
    ${actionsHtml}
  `;

  return div;
}

// ─── Code Artifact Parsing ───
function parseCodeArtifacts(content) {
  const parts = [];
  const regex = /```(\w*)\s*(.*?)\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match;

  while ((match = regex.exec(content)) !== null) {
    if (match.index > lastIndex) {
      const text = content.slice(lastIndex, match.index).trim();
      if (text) parts.push({ type: 'text', content: text });
    }
    lastIndex = regex.lastIndex;

    let lang = match[1] || '';
    let filename = match[2]?.trim() || '';
    let code = match[3] || '';

    // Check preceding text for filename: **filename.ext** or ### filename.ext or `filename.ext`
    if (!filename && parts.length > 0 && parts[parts.length - 1].type === 'text') {
      const lines = parts[parts.length - 1].content.split('\n');
      const lastLine = lines[lines.length - 1].trim();
      const fnMatch = lastLine.match(/(?:\*\*|`|#{1,4}\s+)([\w./\\-]+\.\w+)(?:\*\*|`)?$/);
      if (fnMatch) {
        filename = fnMatch[1];
        lines.pop();
        const remaining = lines.join('\n').trim();
        if (remaining) parts[parts.length - 1].content = remaining;
        else parts.pop();
      }
    }

    // Check entire preceding text for "### Attached file: `name`" when no filename found
    if (!filename && parts.length > 0) {
      const allText = parts.filter(p => p.type === 'text').map(p => p.content).join('\n');
      const attachMatch = allText.match(/###\s*Attached file:\s*`([^`]+)`/);
      if (attachMatch) {
        filename = attachMatch[1];
      }
    }

    // Check first line for "// File: ..." pattern
    if (!filename && code) {
      const firstLine = code.split('\n')[0];
      const marker = firstLine.match(/^(?:\/\/|#|--|\/\*)\s*(?:File|file):\s*(.+)/);
      if (marker) {
        filename = marker[1].trim();
        code = code.split('\n').slice(1).join('\n');
      }
    }

    parts.push({ type: 'code', language: lang, filename, code: code.trim() });
  }

  if (lastIndex < content.length) {
    const text = content.slice(lastIndex).trim();
    if (text) parts.push({ type: 'text', content: text });
  }

  const codeBlocks = parts.filter(p => p.type === 'code');
  const namedBlocks = codeBlocks.filter(p => p.filename);
  return { parts, codeBlocks, namedBlocks, hasMultipleFiles: namedBlocks.length >= 2 };
}

// ─── Render Message Content with Artifact Detection ───
function renderMessageContent(content) {
  const artifacts = parseCodeArtifacts(content);

  if (artifacts.hasMultipleFiles) {
    let html = '';
    const textParts = artifacts.parts.filter(p => p.type === 'text');
    if (textParts.length) {
      html += `<div class="message-content">${formatContent(textParts.map(p => p.content).join('\n\n'))}</div>`;
    }
    html += renderMultiFileViewer(artifacts.namedBlocks);
    const unnamed = artifacts.codeBlocks.filter(b => !b.filename);
    unnamed.forEach(b => { html += renderSingleCodebox(b); });
    return html;
  }

  // Linear rendering: text + individual codeboxes
  if (artifacts.codeBlocks.length > 0) {
    let html = '';
    artifacts.parts.forEach(part => {
      if (part.type === 'text') {
        html += `<div class="message-content">${formatContent(part.content)}</div>`;
      } else {
        html += renderSingleCodebox(part);
      }
    });
    return html || '<div class="message-content"></div>';
  }

  return `<div class="message-content">${formatContent(content)}</div>`;
}

// ─── Single Codebox ───
function renderSingleCodebox(file) {
  const id = 'cb-' + Date.now() + '-' + Math.random().toString(36).slice(2, 6);
  return `
    <div class="codebox" id="${id}">
      <div class="codebox-header">
        ${file.filename ? `<span class="artifact-filename">${esc(file.filename)}</span>` : ''}
        ${file.language ? `<span class="codebox-lang">${esc(file.language)}</span>` : ''}
        <button class="codebox-edit" data-codebox="${id}">Edit</button>
        <button class="codebox-save" data-codebox="${id}">Save</button>
        <button class="codebox-copy" data-codebox="${id}">Copy</button>
        ${file.filename ? `<button class="codebox-download" data-codebox="${id}" data-filename="${esc(file.filename)}">↓ Download</button>` : ''}
      </div>
      <pre><code>${esc(file.code)}</code></pre>
      <textarea class="code-editor" spellcheck="false">${esc(file.code)}</textarea>
    </div>
  `;
}

// ─── Multi-file Artifact Viewer ───
function renderMultiFileViewer(files) {
  const id = 'av-' + Date.now();
  _artifactStore[id] = { files, activeIndex: 0 };

  const tree = buildFileTree(files);
  const treeHtml = renderFileTreeHtml(tree, id);

  return `
    <div class="artifact-viewer" id="${id}">
      <div class="artifact-header">
        <span class="artifact-title">📁 Generated Code</span>
        <span class="artifact-count">${files.length} files</span>
        <button class="artifact-copy-all" data-viewer="${id}">Copy All</button>
        <button class="artifact-download-all" data-viewer="${id}">↓ Download All</button>
      </div>
      <div class="artifact-body">
        <div class="artifact-tree">${treeHtml}</div>
        <div class="artifact-code">
          <div class="artifact-code-header">
            <span class="artifact-filename" id="${id}-filename">${esc(files[0]?.filename || '')}</span>
            <span class="artifact-lang" id="${id}-lang">${esc(files[0]?.language || '')}</span>
            <button class="artifact-edit" data-viewer="${id}">Edit</button>
            <button class="codebox-save" data-viewer="${id}">Save</button>
            <button class="artifact-copy" data-viewer="${id}">Copy</button>
            <button class="artifact-download" data-viewer="${id}">↓ Download</button>
          </div>
          <pre><code id="${id}-code">${esc(files[0]?.code || '')}</code></pre>
          <textarea class="code-editor" id="${id}-editor" spellcheck="false">${esc(files[0]?.code || '')}</textarea>
        </div>
      </div>
    </div>
  `;
}

function buildFileTree(files) {
  const tree = {};
  files.forEach((file, index) => {
    const parts = file.filename.split('/');
    if (parts.length === 1) {
      if (!tree['']) tree[''] = [];
      tree[''].push({ ...file, index });
    } else {
      const dir = parts.slice(0, -1).join('/');
      if (!tree[dir]) tree[dir] = [];
      tree[dir].push({ ...file, index, shortName: parts[parts.length - 1] });
    }
  });
  return tree;
}

function renderFileTreeHtml(tree, viewerId) {
  let html = '';
  if (tree['']) {
    tree[''].forEach(file => {
      html += `<div class="tree-item${file.index === 0 ? ' active' : ''}" data-viewer="${viewerId}" data-file-idx="${file.index}">
        <span class="tree-icon">📄</span><span class="tree-name">${esc(file.filename)}</span></div>`;
    });
  }
  Object.entries(tree).forEach(([dir, dirFiles]) => {
    if (dir === '') return;
    html += `<div class="tree-folder"><div class="tree-folder-name">📁 ${esc(dir)}</div><div class="tree-folder-items">`;
    dirFiles.forEach(file => {
      html += `<div class="tree-item${file.index === 0 ? ' active' : ''}" data-viewer="${viewerId}" data-file-idx="${file.index}">
        <span class="tree-icon">📄</span><span class="tree-name">${esc(file.shortName || file.filename)}</span></div>`;
    });
    html += '</div></div>';
  });
  return html;
}

function switchArtifactFile(viewerId, fileIndex) {
  const store = _artifactStore[viewerId];
  if (!store) return;
  store.activeIndex = fileIndex;
  const file = store.files[fileIndex];
  const viewer = document.getElementById(viewerId);
  if (!viewer || !file) return;
  viewer.querySelector('.artifact-filename').textContent = file.filename;
  const langEl = viewer.querySelector('.artifact-lang');
  if (langEl) langEl.textContent = file.language || '';
  viewer.querySelector('.artifact-code pre code').textContent = file.code;
  const editor = viewer.querySelector('.code-editor');
  if (editor) editor.value = file.code;
  // Exit edit mode when switching files
  const codePanel = viewer.querySelector('.artifact-code');
  if (codePanel) codePanel.classList.remove('editing');
  const editBtn = viewer.querySelector('.artifact-edit');
  if (editBtn) editBtn.classList.remove('active');
  viewer.querySelectorAll('.tree-item').forEach(el => {
    el.classList.toggle('active', parseInt(el.dataset.fileIdx) === fileIndex);
  });
}

// ─── Copy Helpers ───
function copyToClipboard(text, btn) {
  navigator.clipboard.writeText(text).then(() => {
    const orig = btn.textContent;
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = orig; }, 1500);
  });
}

function downloadFile(filename, content) {
  const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename || 'file.txt';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

// ─── Code Edit Helpers ───
function toggleCodeEdit(container, btn) {
  const isEditing = container.classList.toggle('editing');
  btn.classList.toggle('active', isEditing);
  btn.textContent = isEditing ? 'Cancel' : 'Edit';
  if (isEditing) {
    const editor = container.querySelector('.code-editor');
    const code = container.querySelector('pre code');
    if (editor && code) {
      editor.value = code.textContent;
      editor.focus();
    }
  }
}

function saveCodeEdit(box) {
  const editor = box.querySelector('.code-editor');
  const code = box.querySelector('pre code');
  if (editor && code) {
    code.textContent = editor.value;
    box.classList.remove('editing');
    const editBtn = box.querySelector('.codebox-edit');
    if (editBtn) { editBtn.classList.remove('active'); editBtn.textContent = 'Edit'; }
  }
}

function saveArtifactEdit(viewerId, codePanel) {
  const store = _artifactStore[viewerId];
  if (!store) return;
  const editor = codePanel.querySelector('.code-editor');
  const code = codePanel.querySelector('pre code');
  if (editor && code) {
    const newCode = editor.value;
    code.textContent = newCode;
    store.files[store.activeIndex].code = newCode;
    codePanel.classList.remove('editing');
    const editBtn = codePanel.closest('.artifact-viewer')?.querySelector('.artifact-edit');
    if (editBtn) { editBtn.classList.remove('active'); editBtn.textContent = 'Edit'; }
  }
}

// ─── Agent Activity Visualization ───
function renderAgentActivity(msg) {
  const rp = msg.routing_plan;
  const prov = msg.provenance;
  const metrics = msg.metrics;
  if (!rp && (!prov || !prov.length)) return '';

  const isCodeMode = rp?.strategy === 'dialectical_critique';
  if (isCodeMode) return renderCodeModeReasoning(msg);

  // Normal mode
  const summary = [];
  if (metrics?.models_used) summary.push(`${metrics.models_used.length} agent${metrics.models_used.length > 1 ? 's' : ''}`);
  if (metrics?.rounds) summary.push(`${metrics.rounds} round${metrics.rounds > 1 ? 's' : ''}`);
  if (metrics?.latency_s != null) summary.push(`${metrics.latency_s}s`);

  const rounds = {};
  (prov || []).forEach(p => {
    const r = p.round || 1;
    if (!rounds[r]) rounds[r] = [];
    rounds[r].push(p);
  });

  let roundsHtml = '';
  Object.entries(rounds).forEach(([roundNum, agents]) => {
    roundsHtml += `<div class="flow-round"><div class="round-label">Round ${roundNum}</div><div class="flow-agents">`;
    agents.forEach(a => {
      const fullOutput = a.output || '';
      const hasOutput = fullOutput.length > 0;
      const worldCtx = a.world_context || '';
      const hasCtx = worldCtx && worldCtx.trim().length > 10;
      roundsHtml += `
        <div class="flow-agent complete${hasOutput ? ' has-output' : ''}">
          <div class="agent-model-name" title="${esc(a.model)}">${esc(shortModelName(a.model))}</div>
          <div class="agent-task-desc">${esc(a.reason || a.subtask_id)}</div>
          <div class="agent-meta">
            <span class="agent-status">✓</span>
            ${a.usage?.completion_tokens ? `<span>${a.usage.completion_tokens} tok</span>` : ''}
            ${hasCtx ? `<button class="agent-show-output" data-toggle="agent-world-ctx">Context ▸</button>` : ''}
            ${hasOutput ? `<button class="agent-show-output" data-toggle="agent-output">Output ▸</button>` : ''}
          </div>
          ${hasCtx ? `<div class="agent-world-ctx"><pre class="agent-context-pre">${esc(worldCtx)}</pre></div>` : ''}
          ${hasOutput ? `<div class="agent-output">${formatContent(fullOutput)}</div>` : ''}
        </div>`;
    });
    roundsHtml += '</div></div>';
  });

  return `
    <div class="agent-activity">
      <div class="activity-header">
        <span class="activity-icon">⚡</span>
        <span class="activity-title">Agent Activity</span>
        <span class="activity-summary">${summary.join(' · ')}</span>
        <span class="activity-toggle">▸</span>
      </div>
      <div class="activity-body">
        ${rp?.analysis ? `
          <div class="activity-section">
            <div class="section-label">Routing Plan</div>
            <div class="routing-plan">
              <div class="plan-analysis">${esc(rp.analysis)}</div>
              <div class="plan-meta">
                <span>Strategy: ${esc(rp.strategy || 'parallel')}</span>
                ${rp.notes ? `<span>${esc(rp.notes)}</span>` : ''}
                ${rp.router_model ? `<span>Router: ${esc(shortModelName(rp.router_model))}</span>` : ''}
              </div>
            </div>
          </div>` : ''}
        ${rp?.router_raw ? `
          <div class="activity-section">
            <div class="section-label router-raw-label">
              🧠 Router Reasoning
              <button class="reveal-btn">Show ▾</button>
            </div>
            <div class="router-raw-body"><pre class="router-raw-pre">${esc(rp.router_raw)}</pre></div>
          </div>` : ''}
        ${roundsHtml ? `
          <div class="activity-section">
            <div class="section-label">Agent Contributions</div>
            <div class="agent-flow">${roundsHtml}</div>
          </div>` : ''}
        ${rp?.synth_model ? `
          <div class="activity-section synth-section">
            <div class="section-label">🔗 Synthesis</div>
            <div class="synth-info">
              <span class="synth-model-badge">${esc(shortModelName(rp.synth_model))}</span>
              <span class="synth-desc">Combined all agent outputs into the final response above</span>
            </div>
          </div>` : ''}
        ${metrics ? `
          <div class="activity-section">
            <div class="section-label">Metrics</div>
            <div class="metrics-grid">
              ${metrics.latency_s != null ? `<div class="metric"><span class="metric-label">Latency</span><span class="metric-value">${metrics.latency_s}s</span></div>` : ''}
              ${metrics.rounds != null ? `<div class="metric"><span class="metric-label">Rounds</span><span class="metric-value">${metrics.rounds}</span></div>` : ''}
              ${metrics.subtask_count != null ? `<div class="metric"><span class="metric-label">Tasks</span><span class="metric-value">${metrics.subtask_count}</span></div>` : ''}
            </div>
          </div>` : ''}
      </div>
    </div>`;
}

// ─── Code Mode Reasoning Panel ───
function renderCodeModeReasoning(msg) {
  const debate = msg.debate_log || [];
  const metrics = msg.metrics || {};

  const summary = [];
  if (metrics.iterations) summary.push(`${metrics.iterations} round${metrics.iterations > 1 ? 's' : ''}`);
  summary.push(metrics.consensus ? 'Consensus' : 'No consensus');
  if (metrics.latency_s != null) summary.push(`${metrics.latency_s}s`);

  // ── Group flat debate_log entries into rounds ──
  // debate_log is flat: [{iteration,phase,model,content}, {iteration,phase,critiques}, ...]
  // Group by iteration so each round shows coder + critics together.
  const rounds = {};
  debate.forEach(entry => {
    const iter = entry.iteration ?? 0;
    if (!rounds[iter]) rounds[iter] = { coder: null, critics: [] };
    if (entry.phase === 'initial_code' || entry.phase === 'revision') {
      rounds[iter].coder = { model: entry.model || '', content: entry.content || '' };
    } else if (entry.phase === 'critique') {
      rounds[iter].critics = entry.critiques || [];
    }
  });

  let roundsHtml = '';
  const sortedIters = Object.keys(rounds).map(Number).sort((a, b) => a - b);
  sortedIters.forEach(iter => {
    const round = rounds[iter];
    const label = iter === 0 ? 'Initial Generation' : `Round ${iter}`;
    roundsHtml += `<div class="critique-round"><div class="round-label">${esc(label)}</div>`;

    if (round.coder) {
      const fullCode = round.coder.content;
      const preview = fullCode.slice(0, 600);
      const isLong = fullCode.length > 600;
      const uid = `coder-expand-${iter}`;
      roundsHtml += `
        <div class="critique-entry coder">
          <div class="critique-head">
            <span class="critique-role">${iter === 0 ? '🖥️ Coder' : '🔄 Revision'}</span>
            <span class="critique-model">${esc(shortModelName(round.coder.model || metrics.coder || ''))}</span>
            ${isLong ? `<button class="critique-expand-btn" data-expand="${uid}">Show full ▸</button>` : ''}
          </div>
          <div class="critique-content">
            <div class="critique-preview" id="${uid}-preview">${formatContent(preview + (isLong ? '...' : ''))}</div>
            ${isLong ? `<div class="critique-full hidden" id="${uid}-full">${formatContent(fullCode)}</div>` : ''}
          </div>
        </div>`;
    }

    round.critics.forEach((c, ci) => {
      const verdict = c.verdict || 'REVIEW';
      const issues = c.issues || [];
      const suggestions = c.suggestions || [];
      const summaryText = c.summary || '';
      const uid = `critic-expand-${iter}-${ci}`;

      // Build full feedback text from structured data
      let feedbackParts = [];
      if (summaryText) feedbackParts.push(summaryText);
      if (issues.length) feedbackParts.push('**Issues:**\n' + issues.map(x => `- ${x}`).join('\n'));
      if (suggestions.length) feedbackParts.push('**Suggestions:**\n' + suggestions.map(x => `- ${x}`).join('\n'));
      const fullFeedback = feedbackParts.join('\n\n');
      const preview = fullFeedback.slice(0, 400);
      const isLong = fullFeedback.length > 400;

      roundsHtml += `
        <div class="critique-entry critic">
          <div class="critique-head">
            <span class="critique-role">🧐 Critic</span>
            <span class="critique-model">${esc(shortModelName(c.model || ''))}</span>
            <span class="critique-verdict ${verdict.toLowerCase()}">${esc(verdict)}</span>
            ${isLong ? `<button class="critique-expand-btn" data-expand="${uid}">Show full ▸</button>` : ''}
          </div>
          <div class="critique-content">
            <div class="critique-preview" id="${uid}-preview">${formatContent(preview + (isLong ? '...' : ''))}</div>
            ${isLong ? `<div class="critique-full hidden" id="${uid}-full">${formatContent(fullFeedback)}</div>` : ''}
          </div>
        </div>`;
    });

    roundsHtml += '</div>';
  });

  return `
    <div class="reasoning-panel">
      <div class="reasoning-header">
        <span class="reasoning-icon">🔍</span>
        <span class="reasoning-title">Code Review Pipeline</span>
        <span class="reasoning-summary">${summary.join(' · ')}</span>
        <span class="reasoning-toggle">▸</span>
      </div>
      <div class="reasoning-body">
        ${msg.routing_plan?.analysis ? `
          <div class="activity-section">
            <div class="section-label">Setup</div>
            <div class="plan-analysis">${esc(msg.routing_plan.analysis)}</div>
          </div>` : ''}
        ${roundsHtml}
        ${metrics.consensus
          ? '<div class="consensus-banner">✓ Consensus reached</div>'
          : '<div class="no-consensus-banner">⚠ ' + esc(metrics.stop_reason || 'Max iterations reached') + '</div>'}
        ${metrics ? `
          <div class="activity-section">
            <div class="section-label">Metrics</div>
            <div class="metrics-grid">
              ${metrics.latency_s != null ? `<div class="metric"><span class="metric-label">Latency</span><span class="metric-value">${metrics.latency_s}s</span></div>` : ''}
              ${metrics.iterations != null ? `<div class="metric"><span class="metric-label">Rounds</span><span class="metric-value">${metrics.iterations}</span></div>` : ''}
            </div>
          </div>` : ''}
      </div>
    </div>`;
}

// ─── Helpers ───
function shortModelName(id) {
  if (!id) return 'Unknown';
  const name = id.split('/').pop() || id;
  return name.split('-').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ')
    .replace(/Gpt/g, 'GPT').replace(/\bO\b/g, 'o');
}

function togglePanel(header) {
  const body = header.nextElementSibling;
  const toggle = header.querySelector('.activity-toggle, .reasoning-toggle');
  if (body) body.classList.toggle('open');
  if (toggle) toggle.classList.toggle('open');
}

/** Auto-scroll only when user is near the bottom of the messages container. */
function smartScroll() {
  const c = document.getElementById('messages');
  if (!c) return;
  const atBottom = c.scrollHeight - c.scrollTop - c.clientHeight < 120;
  if (atBottom) c.scrollTop = c.scrollHeight;
}

function formatContent(text) {
  if (!text) return '';
  // Use marked.js for full markdown rendering, sanitized with DOMPurify
  try {
    const raw = marked.parse(text, { breaks: true, gfm: true });
    return DOMPurify.sanitize(raw, {
      ADD_DATA_URI_TAGS: ['img'],
      ADD_ATTR: ['target'],
    });
  } catch {
    return esc(text);
  }
}

function esc(s) {
  if (!s) return '';
  const d = document.createElement('div');
  d.textContent = s;
  return d.innerHTML;
}

// ─── Send Message (Streaming SSE) ───
async function sendMessage(overrideContent, overrideChatId) {
  const targetChatId = overrideChatId || state.chatId;
  if (!targetChatId && !overrideChatId) {
    await createChat();
    if (!state.chatId) return;
  }
  const chatId = overrideChatId || state.chatId;

  const input = document.getElementById('message-input');
  const content = overrideContent || input.value.trim();
  if (!content && !state.pendingImages.length && !state.pendingFiles.length) return;

  const currentChat = state.chats[chatId];
  if (!overrideContent && currentChat && !currentChat.localOnly && !state.offlineMode
      && (!currentChat.selected_models || currentChat.selected_models.length === 0)) {
    openModelModal();
    return;
  }

  if (!overrideContent) {
    input.value = '';
    autoResize(input);
  }

  const images = overrideContent ? [] : [...state.pendingImages];
  if (!overrideContent) state.pendingImages = [];
  const files = overrideContent ? [] : [...(state.pendingFiles || [])];
  if (!overrideContent) state.pendingFiles = [];
  if (!overrideContent) document.getElementById('image-preview').innerHTML = '';

  const isActiveChat = state.chatId === chatId;
  const container = isActiveChat ? document.getElementById('messages') : null;

  if (isActiveChat) {
    document.getElementById('welcome').classList.add('hidden');
    container.appendChild(createMessageEl({ role: 'user', content, images }));
  }

  // Create streaming response element (only if viewing this chat)
  let msgDiv = null;
  let streamActivity = null;
  let streamContent = null;
  const modelNames = (currentChat?.selected_models || []).map(m => esc(m.name || m.id));

  if (isActiveChat) {
    msgDiv = document.createElement('div');
    msgDiv.className = 'message assistant stream-in-progress';
    msgDiv.innerHTML = `
      <div class="message-header">
        <div class="avatar asst-av">Ü</div>
        <span class="name">Übermensch</span>
      </div>
      <div class="stream-activity"></div>
      <div class="stream-agents"></div>
      <div class="message-content"><span class="stream-cursor"></span></div>
    `;
    container.appendChild(msgDiv);
    container.scrollTop = container.scrollHeight;
    streamActivity = msgDiv.querySelector('.stream-activity');
    streamContent = msgDiv.querySelector('.message-content');
  }

  const sendBtn = document.getElementById('send-btn');
  sendBtn.disabled = true;

  if (currentChat?.localOnly || state.offlineMode) {
    if (streamContent) streamContent.innerHTML = 'Frontend preview mode — backend unavailable.';
    if (currentChat) {
      currentChat.messages = currentChat.messages || [];
      currentChat.messages.push({ role: 'user', content, images });
      currentChat.messages.push({ role: 'assistant', content: 'Frontend preview mode — backend unavailable.' });
      if (currentChat.title === 'New Chat' && content) {
        currentChat.title = content.slice(0, 50) + (content.length > 50 ? '…' : '');
        if (isActiveChat) updateChatTitle(currentChat.title);
      }
      renderSidebar();
    }
    sendBtn.disabled = false;
    return;
  }

  // Track this stream
  const streamState = { fullText: '', metaResult: null, done: false, agentTexts: {} };
  _activeStreams[chatId] = streamState;

  // Stream via SSE (runs in background even if user switches chats)
  try {
    const headers = { 'Content-Type': 'application/json' };
    if (state.session?.access_token) {
      headers['Authorization'] = `Bearer ${state.session.access_token}`;
    }

    const response = await fetch(`${API}/api/chats/${chatId}/stream`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ content, images, files }),
    });

    if (response.status === 401) {
      state.session = null;
      state.user = null;
      showAuthScreen();
      throw new Error('Session expired. Please sign in again.');
    }

    if (!response.ok) {
      const t = await response.text();
      throw new Error(t);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      // Check if user is still viewing this chat
      const viewing = state.chatId === chatId;
      // Re-acquire DOM refs if user came back to this chat
      if (viewing && !msgDiv) {
        // User came back — find or create the streaming element
        const existingIndicator = document.querySelector('.stream-in-progress');
        if (existingIndicator) {
          msgDiv = existingIndicator;
          streamActivity = msgDiv.querySelector('.stream-activity');
          streamContent = msgDiv.querySelector('.message-content');
        }
      }
      if (!viewing) {
        msgDiv = null;
        streamActivity = null;
        streamContent = null;
      }

      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        const payload = line.slice(6).trim();
        if (!payload) continue;

        let event;
        try { event = JSON.parse(payload); } catch { continue; }

        switch (event.type) {
          case 'status':
            if (streamActivity) updateStreamStatus(streamActivity, event.phase, modelNames);
            break;
          case 'routing':
            streamState.routingData = event.data;
            if (streamActivity) updateStreamRouting(streamActivity, event.data);
            break;
          case 'subtask':
            if (streamActivity) updateStreamSubtask(streamActivity, event.data);
            break;
          case 'agent_start': {
            const d = event.data;
            streamState.agentTexts[d.subtask_id] = { model: d.model, reason: d.reason || d.subtask_id, text: '', worldContext: d.world_context || '' };
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl) addAgentPanel(agentsEl, d);
            }
            break;
          }
          case 'agent_token': {
            const d = event.data;
            if (streamState.agentTexts[d.subtask_id]) {
              streamState.agentTexts[d.subtask_id].text += d.content;
            }
            if (msgDiv) {
              const panel = msgDiv.querySelector(`[data-agent-id="${CSS.escape(d.subtask_id)}"] .agent-panel-content`);
              if (panel) {
                panel.innerHTML = formatContent(streamState.agentTexts[d.subtask_id]?.text || d.content);
                smartScroll();
              }
            }
            break;
          }
          case 'agent_done': {
            const d = event.data;
            if (msgDiv) {
              const panel = msgDiv.querySelector(`[data-agent-id="${CSS.escape(d.subtask_id)}"]`);
              if (panel) {
                panel.classList.add('agent-complete');
                // Append generated images if present
                if (d.images && d.images.length) {
                  const content = panel.querySelector('.agent-panel-content');
                  if (content) {
                    const imgsHtml = d.images.map((src, i) =>
                      `<div class="gen-image-wrap"><img class="gen-image" src="${esc(src)}" alt="Generated image ${i+1}"></div>`
                    ).join('');
                    content.insertAdjacentHTML('beforeend', imgsHtml);
                  }
                }
              }
            }
            break;
          }
          case 'synth_start': {
            const d = event.data;
            streamState.synthModel = d.model;
            streamState.synthPrompt = d.prompt || '';
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl && d.model) {
                addSynthPanel(agentsEl, d.model);
              }
            }
            break;
          }
          case 'synth_done': {
            if (msgDiv) {
              const synthPanel = msgDiv.querySelector('[data-agent-id="__synthesis__"]');
              if (synthPanel) synthPanel.classList.add('agent-complete');
            }
            break;
          }

          // ─── Code Mode Live Streaming Events ───
          case 'iteration_start': {
            const d = event.data;
            streamState.cmIteration = d.iteration;
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl) addIterationHeader(agentsEl, d.iteration);
            }
            break;
          }
          case 'code_start': {
            const d = event.data;
            streamState.cmCoderText = '';
            streamState.cmIteration = d.iteration;
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl) addCoderPanel(agentsEl, d);
            }
            break;
          }
          case 'code_token': {
            const d = event.data;
            streamState.cmCoderText = (streamState.cmCoderText || '') + d.content;
            if (msgDiv) {
              const iter = streamState.cmIteration ?? 0;
              const panel = msgDiv.querySelector(`[data-agent-id="coder-${iter}"] .agent-panel-content`);
              if (panel) {
                panel.innerHTML = formatContent(streamState.cmCoderText);
                smartScroll();
              }
            }
            break;
          }
          case 'code_done': {
            const d = event.data;
            if (msgDiv) {
              const panel = msgDiv.querySelector(`[data-agent-id="coder-${d.iteration}"]`);
              if (panel) {
                panel.classList.add('agent-complete');
                const status = panel.querySelector('.agent-panel-status');
                if (status) status.textContent = 'done';
              }
            }
            break;
          }
          case 'critique_start': {
            const d = event.data;
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl) addCriticPanel(agentsEl, d);
            }
            break;
          }
          case 'critique_done': {
            const d = event.data;
            if (msgDiv) {
              const agentsEl = msgDiv.querySelector('.stream-agents');
              if (agentsEl) updateCriticPanel(agentsEl, d);
            }
            break;
          }

          case 'token':
            streamState.fullText += event.content;
            if (msgDiv) {
              // update synth panel if it exists
              const synthContent = msgDiv.querySelector('[data-agent-id="__synthesis__"] .agent-panel-content');
              if (synthContent) {
                synthContent.innerHTML = formatContent(streamState.fullText);
              }
            }
            if (streamContent) {
              streamContent.innerHTML = formatContent(streamState.fullText) + '<span class="stream-cursor"></span>';
              const c = document.getElementById('messages');
              smartScroll();
            }
            break;
          case 'meta':
            streamState.metaResult = event.data;
            break;
          case 'revision_error': {
            // Critique loop hit an error but preserved content — show warning, don't lose content
            const errData = event.data || {};
            const errMsg = `\n\n> **Critique loop error**: ${errData.error || 'unknown'}${errData.kept_previous ? ' (kept previous code)' : ''}`;
            if (streamState.cmCoderText) {
              streamState.fullText = streamState.cmCoderText + errMsg;
            } else {
              streamState.fullText += errMsg;
            }
            if (streamContent) streamContent.innerHTML = formatContent(streamState.fullText);
            break;
          }
          case 'error':
            // If we have code mode content, preserve it alongside the error
            if (streamState.cmCoderText && !streamState.fullText) {
              streamState.fullText = streamState.cmCoderText;
            }
            streamState.fullText += '\n\n' + (event.message || 'An error occurred.');
            if (streamContent) streamContent.innerHTML = formatContent(streamState.fullText);
            break;
          case 'done':
            // For code mode: if fullText is empty but we have code content, use it
            if (!streamState.fullText && streamState.cmCoderText) {
              streamState.fullText = streamState.cmCoderText;
            }
            if (msgDiv) finalizeStreamedMessage(msgDiv, streamState.fullText, streamState.metaResult);
            break;
        }
      }
    }

    // If we didn't get a done event, finalize anyway
    // For code mode: recover code content even if fullText is empty
    if (!streamState.fullText && streamState.cmCoderText) {
      streamState.fullText = streamState.cmCoderText;
    }
    if (!streamState.metaResult && streamState.fullText && msgDiv) {
      finalizeStreamedMessage(msgDiv, streamState.fullText, null);
    }

    // Refresh chat data
    streamState.done = true;
    const chatData = await api('GET', `/api/chats/${chatId}`);
    state.chats[chatId] = chatData;

    // If user is viewing this chat, re-render with full server data
    if (state.chatId === chatId) {
      renderMessages(chatData.messages || []);
      updateChatTitle(chatData.title);
    }
    renderSidebar();
  } catch (e) {
    // Preserve whatever code content we have, even on error
    const recoveredText = streamState.cmCoderText || streamState.fullText || '';
    if (streamContent) {
      if (recoveredText) {
        streamContent.innerHTML = formatContent(recoveredText) + `<div class="error-banner">Error: ${esc(e.message)}</div>`;
      } else {
        streamContent.innerHTML = `Error: ${esc(e.message)}`;
      }
    }
    if (streamActivity) streamActivity.innerHTML = '';
  } finally {
    streamState.done = true;
    delete _activeStreams[chatId];
    sendBtn.disabled = false;
  }
}

// ─── Streaming UI Helpers ───

function updateStreamRouting(el, data) {
  if (!data) return;
  const subtasksHtml = (data.subtasks || []).map(st => `
    <div class="stream-subtask pending" data-subtask="${esc(st.id)}">
      <span class="stream-st-model">${esc(shortModelName(st.model))}</span>
      <span class="stream-st-reason">${esc(st.reason || st.id)}</span>
      <span class="stream-st-status">⏳</span>
    </div>
  `).join('');

  el.innerHTML = `
    <div class="stream-status">
      <div class="phase-spinner"></div>
      <span class="stream-phase-label">Agents working in parallel...</span>
    </div>
    <div class="stream-routing-detail">
      ${data.analysis ? `<div class="stream-plan"><strong>Router Analysis:</strong> ${esc(data.analysis)}</div>` : ''}
      ${data.strategy ? `<div class="stream-strategy"><strong>Strategy:</strong> ${esc(data.strategy)}</div>` : ''}
      ${data.notes ? `<div class="stream-notes"><strong>Notes:</strong> ${esc(data.notes)}</div>` : ''}
    </div>
    <div class="stream-subtasks">${subtasksHtml}</div>
  `;
}

function updateStreamStatus(el, phase, modelNames) {
  // Don't replace routing panel — just update the status label
  const existingStatus = el.querySelector('.stream-status');
  const labels = {
    routing: 'Analyzing your request...',
    executing: 'Agents working in parallel...',
    synthesizing: 'Synthesizing final response...',
  };
  const label = labels[phase] || phase;

  if (existingStatus && el.querySelector('.stream-routing-detail')) {
    // Routing info is visible — just update the label, don't destroy routing
    existingStatus.querySelector('.stream-phase-label').textContent = label;
    return;
  }

  const modelsHtml = modelNames?.length
    ? '<div class="loading-models">' + modelNames.map(n => `<span class="loading-model-chip">${n}</span>`).join('') + '</div>'
    : '';
  el.innerHTML = `
    <div class="stream-status">
      <div class="phase-spinner"></div>
      <span class="stream-phase-label">${label}</span>
    </div>
    ${modelsHtml}
  `;
}

// ─── Live Agent Panel ───
function addAgentPanel(container, data) {
  const panel = document.createElement('div');
  panel.className = 'agent-panel';
  panel.dataset.agentId = data.subtask_id;

  const worldContext = data.world_context || '';
  const hasContext = worldContext && worldContext.trim().length > 10;

  panel.innerHTML = `
    <div class="agent-panel-header">
      <span class="agent-panel-indicator"></span>
      <span class="agent-panel-model">${esc(shortModelName(data.model))}</span>
      <span class="agent-panel-task">${esc(data.reason || data.subtask_id)}</span>
      <span class="agent-panel-status">streaming...</span>
      <span class="agent-panel-toggle">▾</span>
    </div>
    ${hasContext ? `
    <div class="agent-context-bar">
      <button class="agent-context-toggle">
        👁 Context seen by this agent ▸
      </button>
      <div class="agent-context-body hidden"><pre class="agent-context-pre">${esc(worldContext)}</pre></div>
    </div>` : ''}
    <div class="agent-panel-content"><span class="stream-cursor"></span></div>
  `;
  container.appendChild(panel);
}

function addSynthPanel(container, model) {
  const panel = document.createElement('div');
  panel.className = 'agent-panel synth-panel';
  panel.dataset.agentId = '__synthesis__';
  panel.innerHTML = `
    <div class="agent-panel-header">
      <span class="agent-panel-indicator synth-indicator"></span>
      <span class="agent-panel-model">${esc(shortModelName(model))}</span>
      <span class="agent-panel-task">Synthesizing final answer…</span>
      <span class="agent-panel-status">combining...</span>
      <span class="agent-panel-toggle">▾</span>
    </div>
    <div class="agent-panel-content"><span class="stream-cursor"></span></div>
  `;
  container.appendChild(panel);
}

// ─── Code Mode Live Panels ───

function addIterationHeader(container, iteration) {
  const hdr = document.createElement('div');
  hdr.className = 'cm-iteration-header';
  hdr.innerHTML = `<span class="cm-iteration-badge">Round ${iteration}</span>`;
  container.appendChild(hdr);
}

function addCoderPanel(container, data) {
  const panel = document.createElement('div');
  panel.className = 'agent-panel cm-coder-panel';
  panel.dataset.agentId = `coder-${data.iteration}`;
  const phaseLabel = data.phase === 'initial' ? 'Writing initial code…' : `Revising (Round ${data.iteration})…`;
  panel.innerHTML = `
    <div class="agent-panel-header">
      <span class="agent-panel-indicator cm-coder-indicator"></span>
      <span class="agent-panel-model">&lt;/&gt; ${esc(shortModelName(data.model))}</span>
      <span class="agent-panel-task">${phaseLabel}</span>
      <span class="agent-panel-status">streaming...</span>
      <span class="agent-panel-toggle">▾</span>
    </div>
    <div class="agent-panel-content cm-code-content"><span class="stream-cursor"></span></div>
  `;
  container.appendChild(panel);
}

function addCriticPanel(container, data) {
  const panel = document.createElement('div');
  panel.className = 'agent-panel cm-critic-panel';
  panel.dataset.agentId = `critic-${data.iteration}-${data.model}`;
  panel.innerHTML = `
    <div class="agent-panel-header">
      <span class="agent-panel-indicator cm-critic-indicator"></span>
      <span class="agent-panel-model">🔍 ${esc(shortModelName(data.model))}</span>
      <span class="agent-panel-task">Reviewing…</span>
      <span class="agent-panel-status">evaluating...</span>
      <span class="agent-panel-toggle">▾</span>
    </div>
    <div class="agent-panel-content cm-critic-content"><span class="stream-cursor"></span></div>
  `;
  container.appendChild(panel);
}

function updateCriticPanel(container, data) {
  const panel = container.querySelector(`[data-agent-id="critic-${data.iteration}-${CSS.escape(data.model)}"]`);
  if (!panel) return;
  const content = panel.querySelector('.agent-panel-content');
  const status = panel.querySelector('.agent-panel-status');
  const indicator = panel.querySelector('.agent-panel-indicator');

  const isAccept = data.verdict === 'ACCEPT';
  panel.classList.add('agent-complete');
  status.textContent = isAccept ? '✓ ACCEPT' : '✎ REVISE';
  status.classList.add(isAccept ? 'cm-accept' : 'cm-revise');
  indicator.classList.add(isAccept ? 'cm-accept-indicator' : 'cm-revise-indicator');

  let html = `<div class="cm-verdict ${isAccept ? 'cm-verdict-accept' : 'cm-verdict-revise'}">${data.verdict}</div>`;
  if (data.summary) html += `<div class="cm-critique-summary">${esc(data.summary)}</div>`;
  if (data.issues && data.issues.length) {
    html += `<div class="cm-critique-issues"><strong>Issues:</strong><ul>${data.issues.map(i => `<li>${esc(i)}</li>`).join('')}</ul></div>`;
  }
  if (data.suggestions && data.suggestions.length) {
    html += `<div class="cm-critique-suggestions"><strong>Suggestions:</strong><ul>${data.suggestions.map(s => `<li>${esc(s)}</li>`).join('')}</ul></div>`;
  }
  content.innerHTML = html;
}

function updateStreamSubtask(el, data) {
  if (!data) return;
  const stEl = el.querySelector(`[data-subtask="${CSS.escape(data.subtask_id)}"]`);
  if (stEl) {
    stEl.classList.remove('pending');
    stEl.classList.add('complete');
    stEl.querySelector('.stream-st-status').textContent = '✓';
  }
}

function finalizeStreamedMessage(msgDiv, text, meta) {
  // Remove stream activity and live agent panels
  const streamAct = msgDiv.querySelector('.stream-activity');
  if (streamAct) streamAct.innerHTML = '';
  const streamAgents = msgDiv.querySelector('.stream-agents');
  if (streamAgents) streamAgents.innerHTML = '';

  // Build full message object for rendering
  const msg = {
    role: 'assistant',
    content: text,
    routing_plan: meta?.routing_plan || {},
    provenance: meta?.provenance || [],
    debate_log: meta?.debate_log || [],
    metrics: meta?.metrics || {},
  };

  // Render agent activity panel
  let activityHtml = '';
  if (meta && (msg.routing_plan || (msg.provenance && msg.provenance.length) || (msg.debate_log && msg.debate_log.length))) {
    activityHtml = renderAgentActivity(msg);
  }

  // Render fully formatted content
  const contentHtml = text ? renderMessageContent(text) : '<div class="message-content"></div>';

  // Replace message body (keep header)
  const header = msgDiv.querySelector('.message-header').outerHTML;
  msgDiv.innerHTML = `${header}${activityHtml}${contentHtml}`;
  msgDiv.classList.remove('stream-in-progress');
}

// ─── Background Stream Indicator ───
function appendStreamingIndicator(chatId) {
  const container = document.getElementById('messages');
  if (!container) return;
  const stream = _activeStreams[chatId];
  if (!stream || stream.done) return;

  const msgDiv = document.createElement('div');
  msgDiv.className = 'message assistant stream-in-progress';
  msgDiv.innerHTML = `
    <div class="message-header">
      <div class="avatar asst-av">Ü</div>
      <span class="name">Übermensch</span>
    </div>
    <div class="stream-activity">
      <div class="stream-status">
        <div class="phase-spinner"></div>
        <span class="stream-phase-label">Processing...</span>
      </div>
    </div>
    <div class="stream-agents"></div>
    <div class="message-content">${stream.fullText ? formatContent(stream.fullText) + '<span class="stream-cursor"></span>' : '<span class="stream-cursor"></span>'}</div>
  `;
  container.appendChild(msgDiv);
  container.scrollTop = container.scrollHeight;
}

// ─── Copy Full Message ───
function copyMessageContent(btn) {
  const msgEl = btn.closest('.message');
  if (!msgEl) return;
  const contentEl = msgEl.querySelector('.message-content');
  if (!contentEl) return;
  const text = contentEl.innerText || contentEl.textContent;
  navigator.clipboard.writeText(text).then(() => {
    const orig = btn.textContent;
    btn.textContent = '✓';
    setTimeout(() => { btn.textContent = orig; }, 1500);
  });
}

// ─── Retry Last Message ───
async function retryMessage(btn) {
  if (!state.chatId) return;
  const chat = state.chats[state.chatId];
  if (!chat || !chat.messages || chat.messages.length < 2) return;

  // Find the assistant message being retried
  const msgEl = btn.closest('.message');
  const asstMsgId = msgEl?.dataset?.messageId;

  // Find the corresponding user message (the one right before)
  const msgs = chat.messages;
  let userMsg = null;
  let deleteFromId = null;

  if (asstMsgId) {
    const idx = msgs.findIndex(m => m.id === asstMsgId);
    if (idx > 0 && msgs[idx - 1].role === 'user') {
      userMsg = msgs[idx - 1];
      deleteFromId = userMsg.id;
    }
  }

  if (!userMsg) {
    // Fallback: use the last user message
    for (let i = msgs.length - 1; i >= 0; i--) {
      if (msgs[i].role === 'user') {
        userMsg = msgs[i];
        deleteFromId = userMsg.id;
        break;
      }
    }
  }

  if (!userMsg || !deleteFromId) return;

  const content = userMsg.content;
  const chatId = state.chatId;

  try {
    // Delete messages from the user message onward
    await api('DELETE', `/api/chats/${chatId}/messages/${deleteFromId}/from`);
    // Refresh and re-render
    const chatData = await api('GET', `/api/chats/${chatId}`);
    state.chats[chatId] = chatData;
    renderMessages(chatData.messages || []);
    // Re-send the same message
    await sendMessage(content, chatId);
  } catch (e) {
    console.error('Retry failed:', e);
  }
}

// ─── Edit User Message ───
function startEditMessage(btn) {
  const msgEl = btn.closest('.message');
  if (!msgEl) return;
  const contentEl = msgEl.querySelector('.message-content');
  if (!contentEl) return;

  // Already editing?
  if (msgEl.querySelector('.msg-edit-area')) return;

  const originalText = contentEl.innerText || contentEl.textContent;
  contentEl.classList.add('hidden');

  const editArea = document.createElement('div');
  editArea.className = 'msg-edit-area';
  editArea.innerHTML = `
    <textarea class="msg-edit-input">${esc(originalText)}</textarea>
    <div class="msg-edit-buttons">
      <button class="btn-sm msg-edit-cancel">Cancel</button>
      <button class="btn-primary btn-sm msg-edit-submit">Save & Submit</button>
    </div>
  `;
  contentEl.after(editArea);

  const textarea = editArea.querySelector('.msg-edit-input');
  textarea.focus();
  textarea.setSelectionRange(textarea.value.length, textarea.value.length);

  editArea.querySelector('.msg-edit-cancel').addEventListener('click', () => {
    editArea.remove();
    contentEl.classList.remove('hidden');
  });

  editArea.querySelector('.msg-edit-submit').addEventListener('click', async () => {
    const newContent = textarea.value.trim();
    if (!newContent) return;
    await submitEditMessage(msgEl, newContent);
  });

  textarea.addEventListener('keydown', async (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      const newContent = textarea.value.trim();
      if (!newContent) return;
      await submitEditMessage(msgEl, newContent);
    }
    if (e.key === 'Escape') {
      editArea.remove();
      contentEl.classList.remove('hidden');
    }
  });
}

async function submitEditMessage(msgEl, newContent) {
  const msgId = msgEl.dataset.messageId;
  if (!msgId || !state.chatId) return;

  const chatId = state.chatId;

  try {
    // Delete this message and everything after
    await api('DELETE', `/api/chats/${chatId}/messages/${msgId}/from`);
    // Refresh and re-render
    const chatData = await api('GET', `/api/chats/${chatId}`);
    state.chats[chatId] = chatData;
    renderMessages(chatData.messages || []);
    // Send the edited content
    await sendMessage(newContent, chatId);
  } catch (e) {
    console.error('Edit failed:', e);
  }
}

// ─── Chat CRUD ───
async function createChat() {
  try {
    const chat = await api('POST', '/api/chats', { title: 'New Chat' });
    state.chats[chat.id] = chat;
    state.chatId = chat.id;
    renderSidebar();
    renderModelBar(chat);
    renderMessages([]);
    updateChatTitle(chat.title);
  } catch (e) {
    console.error(e);
    const localId = `local-${Date.now()}`;
    const localChat = {
      id: localId, title: 'New Chat', project_id: null, mode: 'manual',
      code_mode: false, coder_model: null, selected_models: [], messages: [], localOnly: true,
    };
    state.offlineMode = true;
    state.chats[localId] = localChat;
    state.chatId = localId;
    renderSidebar();
    renderModelBar(localChat);
    renderMessages([]);
    updateChatTitle(localChat.title);
  }
}

async function deleteChat(cid) {
  const chat = state.chats[cid];
  const confirmed = await showConfirmModal('Delete Chat', `Delete "${esc(chat?.title || 'this chat')}"? This cannot be undone.`);
  if (!confirmed) return;
  try {
    await api('DELETE', `/api/chats/${cid}`);
    delete state.chats[cid];
    if (state.chatId === cid) {
      state.chatId = null;
      document.getElementById('messages').querySelectorAll('.message, .loading').forEach(e => e.remove());
      document.getElementById('welcome').classList.remove('hidden');
      document.getElementById('selected-models').innerHTML = '';
      updateChatTitle('New Chat');
    }
    renderSidebar();
  } catch (e) { console.error(e); }
}

// ─── Project CRUD ───
async function createProject() {
  const modal = document.getElementById('project-modal');
  const input = document.getElementById('project-name-input');
  input.value = '';
  modal.classList.remove('hidden');
  input.focus();
}

async function submitCreateProject() {
  const input = document.getElementById('project-name-input');
  const name = input.value.trim();
  if (!name) return;
  document.getElementById('project-modal').classList.add('hidden');
  try {
    const p = await api('POST', '/api/projects', { name });
    state.projects[p.id] = p;
    renderSidebar();
  } catch (e) { console.error(e); }
}

async function deleteProject(pid) {
  const proj = state.projects[pid];
  const confirmed = await showConfirmModal('Delete Project', `Delete project "${esc(proj?.name || 'this project')}" and ungroup all its chats?`);
  if (!confirmed) return;
  try {
    await api('DELETE', `/api/projects/${pid}`);
    delete state.projects[pid];
    const chats = await api('GET', '/api/chats');
    state.chats = {};
    chats.forEach(c => state.chats[c.id] = c);
    renderSidebar();
  } catch (e) { console.error(e); }
}

// ─── Confirm Modal ───
function showConfirmModal(title, text) {
  return new Promise((resolve) => {
    pendingConfirm = { resolve };
    document.getElementById('confirm-title').textContent = title;
    document.getElementById('confirm-text').textContent = text;
    document.getElementById('confirm-modal').classList.remove('hidden');
  });
}

function resolveConfirm(result) {
  document.getElementById('confirm-modal').classList.add('hidden');
  if (pendingConfirm) {
    pendingConfirm.resolve(result);
    pendingConfirm = null;
  }
}

// ─── Move Chat ───
function openMoveModal(cid) {
  state.moveChatId = cid;
  const list = document.getElementById('move-project-list');
  list.innerHTML = '';
  Object.values(state.projects).forEach(p => {
    const el = document.createElement('div');
    el.className = 'model-result';
    el.innerHTML = `<div class="mr-name">${esc(p.name)}</div>`;
    el.addEventListener('click', () => moveChat(cid, p.id));
    list.appendChild(el);
  });
  document.getElementById('move-modal').classList.remove('hidden');
}

async function moveChat(cid, projectId) {
  try {
    await api('PUT', `/api/chats/${cid}`, { project_id: projectId });
    state.chats[cid].project_id = projectId;
    document.getElementById('move-modal').classList.add('hidden');
    renderSidebar();
  } catch (e) { console.error(e); }
}

async function removeFromProject(cid) {
  try {
    await api('PUT', `/api/chats/${cid}`, { project_id: null });
    state.chats[cid].project_id = null;
    document.getElementById('move-modal').classList.add('hidden');
    renderSidebar();
  } catch (e) { console.error(e); }
}

// ─── Model Management ───
function openModelModal() {
  document.getElementById('model-modal').classList.remove('hidden');
  document.getElementById('model-search').value = '';
  showDefaultModels();
  document.getElementById('model-search').focus();
}

async function showDefaultModels() {
  const list = document.getElementById('model-results');
  list.innerHTML = '';
  const currentIds = getCurrentModelIds();
  state.defaults.forEach(m => {
    if (currentIds.has(m.id)) return;
    list.appendChild(modelResultEl(m));
  });
}

async function searchModels(query) {
  if (!query.trim()) return showDefaultModels();
  try {
    const results = await api('GET', `/api/models/search?q=${encodeURIComponent(query)}`);
    const list = document.getElementById('model-results');
    list.innerHTML = '';
    const currentIds = getCurrentModelIds();
    results.forEach(m => {
      if (currentIds.has(m.id)) return;
      list.appendChild(modelResultEl(m));
    });
    if (!results.length) {
      list.innerHTML = '<div style="padding:12px;color:var(--text-muted)">No models found</div>';
    }
  } catch (e) { console.error(e); }
}

function modelResultEl(m) {
  const isFree = !m.pricing_completion || parseFloat(m.pricing_completion) === 0;
  const badge = isFree
    ? '<span class="mr-badge mr-badge--free">Free</span>'
    : '<span class="mr-badge mr-badge--paid">Paid</span>';

  // Format context length
  const ctx = m.context_length ? formatCtx(m.context_length) : null;
  const maxOut = m.max_completion_tokens ? formatCtx(m.max_completion_tokens) : null;

  // Format pricing
  const pIn  = formatPrice(m.pricing_prompt);
  const pOut = formatPrice(m.pricing_completion);

  // Modalities
  const hasVision = (m.input_modalities || []).includes('image');

  const metaParts = [];
  if (ctx)    metaParts.push(`<span class="mr-meta-item" title="Context window"><span class="mr-meta-icon">⇄</span>${ctx} ctx</span>`);
  if (maxOut) metaParts.push(`<span class="mr-meta-item" title="Max output tokens"><span class="mr-meta-icon">↓</span>${maxOut} out</span>`);
  if (hasVision) metaParts.push(`<span class="mr-meta-item mr-vision" title="Supports image input"><span class="mr-meta-icon">👁</span>Vision</span>`);

  const pricingLine = isFree
    ? '<span class="mr-pricing mr-pricing--free">Free to use</span>'
    : `<span class="mr-pricing">In: ${pIn}/1M&nbsp;&nbsp;Out: ${pOut}/1M</span>`;

  const desc = m.description ? `<div class="mr-desc">${esc(m.description.slice(0, 110))}${m.description.length > 110 ? '…' : ''}</div>` : '';

  const el = document.createElement('div');
  el.className = 'model-result';
  el.innerHTML = `
    <div class="mr-top">
      <div class="mr-name">${esc(m.name || m.id)}</div>
      ${badge}
    </div>
    <div class="mr-id">${esc(m.id)}</div>
    ${desc}
    <div class="mr-stats">
      <div class="mr-meta">${metaParts.join('')}</div>
      ${pricingLine}
    </div>
  `;
  el.addEventListener('click', () => addModel(m));
  return el;
}

function formatCtx(n) {
  if (!n) return null;
  n = parseInt(n);
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(n % 1_000_000 === 0 ? 0 : 1) + 'M';
  if (n >= 1_000) return (n / 1_000).toFixed(n % 1_000 === 0 ? 0 : 0) + 'K';
  return String(n);
}

function formatPrice(p) {
  if (!p || parseFloat(p) === 0) return 'Free';
  const perM = parseFloat(p) * 1_000_000;
  if (perM < 0.01) return `$${perM.toFixed(4)}`;
  if (perM < 1)    return `$${perM.toFixed(3)}`;
  return `$${perM.toFixed(2)}`;
}

function getCurrentModelIds() {
  if (!state.chatId || !state.chats[state.chatId]) return new Set();
  return new Set((state.chats[state.chatId].selected_models || []).map(m => m.id));
}

async function addModel(m) {
  if (!state.chatId) await createChat();
  const chat = state.chats[state.chatId];
  const models = chat.selected_models || [];
  if (models.length >= 5) return;
  if (models.some(x => x.id === m.id)) return;
  models.push({ id: m.id, name: m.name || m.id, provider: m.provider, strengths: m.strengths || [], pricing_prompt: m.pricing_prompt || null, pricing_completion: m.pricing_completion || null, context_length: m.context_length || null, max_completion_tokens: m.max_completion_tokens || null });
  try {
    await api('PUT', `/api/chats/${state.chatId}`, { selected_models: models });
    chat.selected_models = models;
    renderModelBar(chat);
    document.getElementById('model-modal').classList.add('hidden');
  } catch (e) { console.error(e); }
}

async function removeModel(modelId) {
  const chat = state.chats[state.chatId];
  if (!chat) return;
  const models = (chat.selected_models || []).filter(m => m.id !== modelId);
  try {
    const updates = { selected_models: models };
    if (chat.coder_model === modelId) updates.coder_model = null;
    await api('PUT', `/api/chats/${state.chatId}`, updates);
    chat.selected_models = models;
    if (chat.coder_model === modelId) chat.coder_model = null;
    renderModelBar(chat);
  } catch (e) { console.error(e); }
}

// ─── Router LLM Selector ───
function openRouterModal() {
  document.getElementById('router-modal').classList.remove('hidden');
  document.getElementById('router-search').value = '';
  showDefaultRouterModels();
  document.getElementById('router-search').focus();
}

function showDefaultRouterModels() {
  const list = document.getElementById('router-results');
  list.innerHTML = '';
  const chat = state.chats[state.chatId];
  const currentRouter = chat?.router_model || DEFAULT_ROUTER_MODEL.id;

  // Show default first
  list.appendChild(routerResultEl(DEFAULT_ROUTER_MODEL, currentRouter === DEFAULT_ROUTER_MODEL.id));

  // Then show rest of defaults (first 30)
  state.defaults.slice(0, 30).forEach(m => {
    if (m.id === DEFAULT_ROUTER_MODEL.id) return;
    list.appendChild(routerResultEl(m, currentRouter === m.id));
  });
}

async function searchRouterModels(query) {
  if (!query.trim()) return showDefaultRouterModels();
  try {
    const results = await api('GET', `/api/models/search?q=${encodeURIComponent(query)}`);
    const list = document.getElementById('router-results');
    list.innerHTML = '';
    const chat = state.chats[state.chatId];
    const currentRouter = chat?.router_model || DEFAULT_ROUTER_MODEL.id;
    results.forEach(m => {
      list.appendChild(routerResultEl(m, currentRouter === m.id));
    });
    if (!results.length) {
      list.innerHTML = '<div style="padding:12px;color:var(--text-muted)">No models found</div>';
    }
  } catch (e) { console.error(e); }
}

function routerResultEl(m, isActive) {
  const el = document.createElement('div');
  el.className = 'model-result' + (isActive ? ' active-router' : '');
  el.innerHTML = `
    <div class="mr-name">${esc(m.name || m.id)}${isActive ? ' <span class="router-active-badge">Active</span>' : ''}</div>
    <div class="mr-id">${esc(m.id)}</div>
  `;
  el.addEventListener('click', () => setRouterModel(m.id, m.name || m.id));
  return el;
}

async function setRouterModel(modelId, modelName) {
  if (!state.chatId) await createChat();
  const chat = state.chats[state.chatId];
  if (!chat) return;
  try {
    await api('PUT', `/api/chats/${state.chatId}`, { router_model: modelId });
    chat.router_model = modelId;
    renderModelBar(chat);
    document.getElementById('router-modal').classList.add('hidden');
  } catch (e) { console.error(e); }
}

// ─── Code Toggle ───
async function toggleCode() {
  if (!state.chatId) await createChat();
  if (!state.chatId) return;
  const chat = state.chats[state.chatId];
  const newVal = !chat.code_mode;
  if (chat.localOnly || state.offlineMode) {
    chat.code_mode = newVal;
    if (!newVal) chat.coder_model = null;
    if (newVal && (chat.selected_models || []).length > 1) openCoderModal();
    renderModelBar(chat);
    return;
  }
  try {
    await api('PUT', `/api/chats/${state.chatId}`, { code_mode: newVal });
    chat.code_mode = newVal;
    if (newVal && (chat.selected_models || []).length > 1) openCoderModal();
    renderModelBar(chat);
  } catch (e) { console.error(e); }
}

function openCoderModal() {
  const chat = state.chats[state.chatId];
  if (!chat) return;
  const list = document.getElementById('coder-options');
  list.innerHTML = '';
  (chat.selected_models || []).forEach(m => {
    const el = document.createElement('div');
    el.className = 'model-result';
    el.innerHTML = `<div class="mr-name">${esc(m.name || m.id)}</div><div class="mr-id">${esc(m.id)}</div>`;
    el.addEventListener('click', () => setCoderModel(m.id));
    list.appendChild(el);
  });
  document.getElementById('coder-modal').classList.remove('hidden');
}

async function setCoderModel(modelId) {
  const chat = state.chats[state.chatId];
  if (!chat) return;
  if (chat.localOnly || state.offlineMode) {
    chat.coder_model = modelId;
    document.getElementById('coder-modal').classList.add('hidden');
    renderModelBar(chat);
    return;
  }
  try {
    await api('PUT', `/api/chats/${state.chatId}`, { coder_model: modelId });
    chat.coder_model = modelId;
    document.getElementById('coder-modal').classList.add('hidden');
    renderModelBar(chat);
  } catch (e) { console.error(e); }
}

// ─── File Handling (All Types) ───
function handleFiles(files) {
  for (const f of files) {
    if (f.type.startsWith('image/')) {
      if (state.pendingImages.length >= 5) continue;
      const reader = new FileReader();
      reader.onload = (e) => {
        state.pendingImages.push(e.target.result);
        renderFilePreview();
      };
      reader.readAsDataURL(f);
    } else {
      if ((state.pendingFiles || []).length >= 10) continue;
      if (!state.pendingFiles) state.pendingFiles = [];
      const reader = new FileReader();
      reader.onload = (e) => {
        state.pendingFiles.push({
          name: f.name,
          type: f.type || 'application/octet-stream',
          size: f.size,
          data: e.target.result,
        });
        renderFilePreview();
      };
      reader.readAsDataURL(f);
    }
  }
}

function getFileIcon(name) {
  const ext = (name || '').split('.').pop().toLowerCase();
  const icons = {
    pdf: '📄', csv: '📊', xlsx: '📊', xls: '📊',
    ppt: '📽️', pptx: '📽️', doc: '📝', docx: '📝',
    tex: '📐', txt: '📃', json: '📋', xml: '📋',
    md: '📝', py: '🐍', js: '📜', ts: '📜',
    zip: '📦', rar: '📦', '7z': '📦',
  };
  return icons[ext] || '📎';
}

function renderFilePreview() {
  const container = document.getElementById('image-preview');
  container.innerHTML = '';
  state.pendingImages.forEach((src, i) => {
    const wrap = document.createElement('div');
    wrap.className = 'prev-item';
    wrap.innerHTML = `<img src="${src}" alt="preview"><button class="rm-img" data-idx="${i}" data-kind="image">✕</button>`;
    wrap.querySelector('.rm-img').addEventListener('click', () => {
      state.pendingImages.splice(i, 1);
      renderFilePreview();
    });
    container.appendChild(wrap);
  });
  (state.pendingFiles || []).forEach((f, i) => {
    const wrap = document.createElement('div');
    wrap.className = 'prev-item file-prev';
    wrap.innerHTML = `
      <div class="file-badge">
        <span class="file-icon">${getFileIcon(f.name)}</span>
        <span>${esc(f.name)}</span>
      </div>
      <button class="rm-img" data-idx="${i}" data-kind="file">✕</button>`;
    wrap.querySelector('.rm-img').addEventListener('click', () => {
      state.pendingFiles.splice(i, 1);
      renderFilePreview();
    });
    container.appendChild(wrap);
  });
}

// ─── Textarea auto-resize ───
function autoResize(el) {
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight, 180) + 'px';
}

// ─── Event Listeners ───
function setupListeners() {
  if (listenersBound) return;
  listenersBound = true;

  // Sidebar buttons
  document.getElementById('new-chat-btn').addEventListener('click', createChat);
  document.getElementById('new-project-btn').addEventListener('click', createProject);
  document.getElementById('add-model-btn').addEventListener('click', openModelModal);
  document.getElementById('sign-out-btn').addEventListener('click', signOut);

  // Auth
  document.getElementById('google-oauth-btn').addEventListener('click', handleGoogleOAuth);
  document.getElementById('sign-in-btn').addEventListener('click', handleSignIn);
  document.getElementById('sign-up-btn').addEventListener('click', handleSignUp);
  document.getElementById('auth-password').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && authMode === 'signin') handleSignIn();
  });
  document.getElementById('auth-confirm-password').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') handleSignUp();
  });
  document.getElementById('toggle-auth-mode').addEventListener('click', (e) => {
    e.preventDefault();
    setAuthMode(authMode === 'signin' ? 'signup' : 'signin');
  });

  // Chat title editing
  document.getElementById('chat-title-text').addEventListener('click', startEditChatTitle);

  // Code toggle
  document.getElementById('code-btn').addEventListener('click', toggleCode);

  // Word limit slider
  const wordSlider = document.getElementById('word-limit-slider');
  if (wordSlider) {
    wordSlider.addEventListener('input', (e) => {
      updateWordLimitDisplay(parseInt(e.target.value));
    });
    wordSlider.addEventListener('change', async (e) => {
      const words = parseInt(e.target.value);
      if (!state.chatId) return;
      try {
        await api('PUT', `/api/chats/${state.chatId}`, { max_words: words });
        const chat = state.chats[state.chatId];
        if (chat) chat.max_words = words;
      } catch (err) { console.error('Failed to save word limit', err); }
    });
  }

  // Router LLM selector
  document.getElementById('router-btn').addEventListener('click', openRouterModal);
  document.getElementById('router-search').addEventListener('input', (e) => {
    clearTimeout(state.routerSearchTimeout);
    state.routerSearchTimeout = setTimeout(() => searchRouterModels(e.target.value), 300);
  });
  document.querySelector('.close-router-modal').addEventListener('click', () => {
    document.getElementById('router-modal').classList.add('hidden');
  });
  document.querySelector('#router-modal .modal-overlay').addEventListener('click', () => {
    document.getElementById('router-modal').classList.add('hidden');
  });

  // Message send
  document.getElementById('send-btn').addEventListener('click', () => sendMessage());
  const msgInput = document.getElementById('message-input');
  msgInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  msgInput.addEventListener('input', () => autoResize(msgInput));

  // Image upload
  document.getElementById('attach-btn').addEventListener('click', () => document.getElementById('file-input').click());
  document.getElementById('file-input').addEventListener('change', (e) => handleFiles(e.target.files));

  // Model search
  document.getElementById('model-search').addEventListener('input', (e) => {
    clearTimeout(state.searchTimeout);
    state.searchTimeout = setTimeout(() => searchModels(e.target.value), 300);
  });

  // Project modal
  document.getElementById('project-create-btn').addEventListener('click', submitCreateProject);
  document.getElementById('project-cancel-btn').addEventListener('click', () => {
    document.getElementById('project-modal').classList.add('hidden');
  });
  document.getElementById('project-name-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); submitCreateProject(); }
    if (e.key === 'Escape') document.getElementById('project-modal').classList.add('hidden');
  });
  document.querySelector('.close-project-modal').addEventListener('click', () => {
    document.getElementById('project-modal').classList.add('hidden');
  });

  // Confirm modal
  document.getElementById('confirm-ok-btn').addEventListener('click', () => resolveConfirm(true));
  document.getElementById('confirm-cancel-btn').addEventListener('click', () => resolveConfirm(false));
  document.querySelector('.close-confirm-modal').addEventListener('click', () => resolveConfirm(false));

  // Close modals (model, coder, move)
  document.querySelectorAll('#model-modal .close-modal, #model-modal .modal-overlay').forEach(el => {
    el.addEventListener('click', () => document.getElementById('model-modal').classList.add('hidden'));
  });
  document.querySelector('.close-coder-modal').addEventListener('click', () => {
    document.getElementById('coder-modal').classList.add('hidden');
  });
  document.querySelector('#coder-modal .modal-overlay').addEventListener('click', () => {
    document.getElementById('coder-modal').classList.add('hidden');
  });
  document.querySelector('.close-move-modal').addEventListener('click', () => {
    document.getElementById('move-modal').classList.add('hidden');
  });
  document.querySelector('#move-modal .modal-overlay').addEventListener('click', () => {
    document.getElementById('move-modal').classList.add('hidden');
  });
  document.querySelector('#project-modal .modal-overlay').addEventListener('click', () => {
    document.getElementById('project-modal').classList.add('hidden');
  });
  document.querySelector('#confirm-modal .modal-overlay').addEventListener('click', () => {
    resolveConfirm(false);
  });

  document.getElementById('auto-coder-btn').addEventListener('click', async () => {
    if (!state.chatId) return;
    const chat = state.chats[state.chatId];
    if (!chat) return;
    if (chat.localOnly || state.offlineMode) {
      chat.coder_model = null;
      document.getElementById('coder-modal').classList.add('hidden');
      renderModelBar(chat);
      return;
    }
    await api('PUT', `/api/chats/${state.chatId}`, { coder_model: null });
    chat.coder_model = null;
    document.getElementById('coder-modal').classList.add('hidden');
    renderModelBar(chat);
  });

  document.getElementById('remove-from-project-btn').addEventListener('click', () => {
    if (state.moveChatId) removeFromProject(state.moveChatId);
  });

  // Sidebar delegation for delete/move/rename
  document.addEventListener('click', (e) => {
    // Message action buttons
    const copyBtn = e.target.closest('.msg-copy-btn');
    if (copyBtn) { copyMessageContent(copyBtn); return; }
    const retryBtn = e.target.closest('.msg-retry-btn');
    if (retryBtn) { retryMessage(retryBtn); return; }
    const editBtn = e.target.closest('.msg-edit-btn');
    if (editBtn) { startEditMessage(editBtn); return; }

    // Agent activity / panel toggle (event delegation replaces inline onclick)
    const activityHdr = e.target.closest('.activity-header');
    if (activityHdr) { togglePanel(activityHdr); return; }
    const reasoningHdr = e.target.closest('.reasoning-header');
    if (reasoningHdr) { togglePanel(reasoningHdr); return; }
    const agentPanelHdr = e.target.closest('.agent-panel-header');
    if (agentPanelHdr) { agentPanelHdr.parentElement.classList.toggle('collapsed'); return; }
    const ctxToggle = e.target.closest('.agent-context-toggle');
    if (ctxToggle) { ctxToggle.closest('.agent-panel').querySelector('.agent-context-body').classList.toggle('hidden'); return; }
    const showOutput = e.target.closest('.agent-show-output');
    if (showOutput) {
      const cls = showOutput.dataset.toggle;
      if (cls) showOutput.closest('.flow-agent').querySelector('.' + cls).classList.toggle('expanded');
      return;
    }
    const revealBtn = e.target.closest('.reveal-btn');
    if (revealBtn) {
      const rawBody = revealBtn.closest('.activity-section').querySelector('.router-raw-body');
      rawBody.classList.toggle('open');
      revealBtn.textContent = rawBody.classList.contains('open') ? 'Hide ▴' : 'Show ▾';
      return;
    }
    const expandBtn = e.target.closest('.critique-expand-btn');
    if (expandBtn) {
      const uid = expandBtn.dataset.expand;
      const preview = document.getElementById(uid + '-preview');
      const full = document.getElementById(uid + '-full');
      if (preview && full) {
        const showing = !full.classList.contains('hidden');
        full.classList.toggle('hidden');
        preview.classList.toggle('hidden');
        expandBtn.textContent = showing ? 'Show full ▸' : 'Collapse ▴';
      }
      return;
    }

    const delChat = e.target.closest('.btn-del-chat');
    if (delChat) { e.stopPropagation(); deleteChat(delChat.dataset.id); return; }
    const delProj = e.target.closest('.btn-del-proj');
    if (delProj) { e.stopPropagation(); deleteProject(delProj.dataset.id); return; }
    const moveChat = e.target.closest('.btn-move-chat');
    if (moveChat) { e.stopPropagation(); openMoveModal(moveChat.dataset.id); return; }
    const renameChat = e.target.closest('.btn-rename-chat');
    if (renameChat) { e.stopPropagation(); startRenameChatSidebar(renameChat.dataset.id); return; }

    // Activity / Reasoning panel toggles
    const actHeader = e.target.closest('.activity-header');
    if (actHeader) { togglePanel(actHeader); return; }
    const resHeader = e.target.closest('.reasoning-header');
    if (resHeader) { togglePanel(resHeader); return; }

    // Code copy buttons
    const codeboxCopy = e.target.closest('.codebox-copy');
    if (codeboxCopy) {
      const box = document.getElementById(codeboxCopy.dataset.codebox);
      if (box) {
        const editor = box.querySelector('.code-editor');
        const code = box.classList.contains('editing') && editor ? editor.value : box.querySelector('pre code').textContent;
        copyToClipboard(code, codeboxCopy);
      }
      return;
    }

    // Codebox edit toggle
    const codeboxEdit = e.target.closest('.codebox-edit');
    if (codeboxEdit) {
      const box = document.getElementById(codeboxEdit.dataset.codebox);
      if (box) toggleCodeEdit(box, codeboxEdit);
      return;
    }

    // Codebox save
    const codeboxSave = e.target.closest('.codebox-save[data-codebox]');
    if (codeboxSave) {
      const box = document.getElementById(codeboxSave.dataset.codebox);
      if (box) saveCodeEdit(box);
      return;
    }

    // Artifact viewer edit toggle
    const artifactEdit = e.target.closest('.artifact-edit');
    if (artifactEdit) {
      const vid = artifactEdit.dataset.viewer;
      const viewer = document.getElementById(vid);
      if (viewer) {
        const codePanel = viewer.querySelector('.artifact-code');
        toggleCodeEdit(codePanel, artifactEdit);
      }
      return;
    }

    // Artifact viewer save
    const artifactSave = e.target.closest('.codebox-save[data-viewer]');
    if (artifactSave) {
      const vid = artifactSave.dataset.viewer;
      const viewer = document.getElementById(vid);
      if (viewer) {
        const codePanel = viewer.querySelector('.artifact-code');
        saveArtifactEdit(vid, codePanel);
      }
      return;
    }

    const artifactCopy = e.target.closest('.artifact-copy');
    if (artifactCopy) {
      const vid = artifactCopy.dataset.viewer;
      const store = _artifactStore[vid];
      if (store) copyToClipboard(store.files[store.activeIndex].code, artifactCopy);
      return;
    }
    const artifactCopyAll = e.target.closest('.artifact-copy-all');
    if (artifactCopyAll) {
      const vid = artifactCopyAll.dataset.viewer;
      const store = _artifactStore[vid];
      if (store) {
        const allCode = store.files.map(f => `// ${f.filename}\n${f.code}`).join('\n\n');
        copyToClipboard(allCode, artifactCopyAll);
      }
      return;
    }

    // Download single file from artifact viewer
    const artifactDl = e.target.closest('.artifact-download');
    if (artifactDl) {
      const vid = artifactDl.dataset.viewer;
      const store = _artifactStore[vid];
      if (store) downloadFile(store.files[store.activeIndex].filename, store.files[store.activeIndex].code);
      return;
    }

    // Download all files from artifact viewer (as individual downloads)
    const artifactDlAll = e.target.closest('.artifact-download-all');
    if (artifactDlAll) {
      const vid = artifactDlAll.dataset.viewer;
      const store = _artifactStore[vid];
      if (store) store.files.forEach(f => downloadFile(f.filename, f.code));
      return;
    }

    // Download from single codebox
    const codeboxDl = e.target.closest('.codebox-download');
    if (codeboxDl) {
      const box = document.getElementById(codeboxDl.dataset.codebox);
      const filename = codeboxDl.dataset.filename || 'file.txt';
      if (box) {
        const editor = box.querySelector('.code-editor');
        const code = box.classList.contains('editing') && editor ? editor.value : box.querySelector('pre code').textContent;
        downloadFile(filename, code);
      }
      return;
    }

    // File tree item clicks
    const treeItem = e.target.closest('.tree-item[data-viewer]');
    if (treeItem) {
      switchArtifactFile(treeItem.dataset.viewer, parseInt(treeItem.dataset.fileIdx));
      return;
    }
  });
}

// ─── Boot ───
document.addEventListener('DOMContentLoaded', async () => {
  populateDobSelects();
  setupListeners();
  await initAuth();
});
