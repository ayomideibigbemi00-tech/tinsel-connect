// Tinsel Connect — Phase 1 Beta Client (clean monochrome UI, QR auto-pairing, relay-aware)
const TOKEN_KEY = "tinsel_beta_token";
const CONV_KEY = "tinsel_beta_conv";
const E2EE_KEY = "tinsel_beta_e2ee_key";
const PWA_TIP_KEY = "tinsel_pwa_tip_dismissed";

// Base path works both locally (/beta/) and via Cloudflare Relay (/r/<roomId>/)
const BASE = (() => {
  const m = location.pathname.match(/^(\/r\/[a-zA-Z0-9_-]+)/);
  return m ? m[1] : "";
})();

const state = {
  token: localStorage.getItem(TOKEN_KEY) || localStorage.getItem("tinsel_token"),
  me: null,
  settings: {},
  devices: [],
  conversations: [],
  convId: localStorage.getItem(CONV_KEY),
  messages: [],
  tasks: new Map(),
  page: "chat",
  taskTab: "tasks",
  status: "idle",
  streamText: "",
  online: false,
  mediaPlaying: true,
  mediaActive: false,
  darkMode: false,
  keepAwake: false,
  bluetoothOn: true,
  wifiOn: true,
  powerMenuOpen: false,
  queueOpen: false,
  queueLoading: false,
  queueData: null,
  muted: false,
  volume: 50,
  voice: { recorder: null, chunks: [] },
};

let ws = null;
let wsDelay = 1000;
let pingTimer = null;

const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") node.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return node;
}

const ICONS = {
  chat: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
  tasks: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
  devices: '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
  mic: '<path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/>',
  send: '<line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  play: '<polygon points="6 3 20 12 6 21 6 3"/>',
  pause: '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>',
  prev: '<polygon points="19 20 9 12 19 4 19 20"/><line x1="5" y1="19" x2="5" y2="5"/>',
  next: '<polygon points="5 4 15 12 5 20 5 4"/><line x1="19" y1="5" x2="19" y2="19"/>',
  volume: '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>',
  volumeX: '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/>',
  camera: '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/>',
  clipboard: '<rect x="9" y="2" width="6" height="4" rx="1"/><path d="M8 4H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-2"/>',
  moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
  lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
  bluetooth: '<polyline points="6.5 6.5 17.5 17.5 12 23 12 1 17.5 6.5 6.5 17.5"/>',
  wifi: '<path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>',
  power: '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
  chevronDown: '<polyline points="6 9 12 15 18 9"/>',
  queue: '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
};

function icon(name) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24");
  s.setAttribute("fill", "none");
  s.setAttribute("stroke", "currentColor");
  s.setAttribute("stroke-width", "1.75");
  s.setAttribute("stroke-linecap", "round");
  s.setAttribute("stroke-linejoin", "round");
  s.innerHTML = ICONS[name] || "";
  return s;
}

function toast(msg, err = false) {
  const box = $("#toasts");
  const t = el("div", { class: "toast" + (err ? " err" : ""), text: msg });
  box.append(t);
  setTimeout(() => t.remove(), 4000);
}

function timeAgo(ts) {
  if (!ts) return "";
  const s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  let body = opts.body;
  if (body && !(body instanceof Blob) && typeof body !== "string") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const resp = await fetch(`${BASE}${path}`, { method: opts.method || "GET", headers, body });
  if (resp.status === 401 && path !== "/api/pair") {
    signOut("Session expired. Scan the QR code on your computer to reconnect.");
    throw new Error("unauthorised");
  }
  const data = resp.headers.get("content-type")?.includes("json") ? await resp.json() : null;
  if (!resp.ok) throw new Error((data && data.detail) || `Error ${resp.status}`);
  return data;
}

function signOut(reason) {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(CONV_KEY);
  state.token = null;
  if (ws) ws.close();
  renderPairing(reason);
}

// ---------------------------------------------------------------- pairing
function renderPairing(message = "") {
  const input = el("input", { type: "text", placeholder: "ABCD-EFGH", maxlength: "12", autocapitalize: "characters" });
  const err = el("div", { class: "error", text: message });
  const btn = el("button", { class: "btn primary", type: "submit", text: "Connect Device" });
  const form = el("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      btn.disabled = true;
      err.textContent = "";
      try {
        await redeemCode(input.value.trim());
      } catch (ex) {
        err.textContent = ex.message;
        btn.disabled = false;
      }
    },
  }, el("div", { class: "field" }, el("span", { text: "Pairing code" }), input),
  el("div", { class: "btn-row" }, btn), err);

  const app = $("#app");
  app.className = "";
  app.replaceChildren(el("div", { class: "pair" }, el("div", { class: "card" },
    el("div", { class: "brand-mark", text: "TC" }),
    el("h1", { text: "Connect to your computer" }),
    el("p", { class: "muted small", text: "Enter the one-time code shown in Tinsel Connect on your desktop, or scan the QR code." }),
    form)));
  input.focus();
}

async function redeemCode(code) {
  const platform = /iPhone|iPad/.test(navigator.userAgent) ? "iOS" :
    /Android/.test(navigator.userAgent) ? "Android" : "Browser";
  const data = await api("/api/pair", { method: "POST", body: { code, platform } });
  if (data.kind !== "client") throw new Error("That code is for a computer agent, not a phone.");
  state.token = data.token;
  localStorage.setItem(TOKEN_KEY, data.token);
  await boot();
}

// ---------------------------------------------------------------- websocket
function connectWS() {
  if (!state.token) return;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}${BASE}/ws/client`);
  ws.onopen = () => ws.send(JSON.stringify({ token: state.token }));
  ws.onmessage = (e) => {
    try { onEvent(JSON.parse(e.data)); } catch { /* ignore */ }
  };
  ws.onclose = () => {
    state.online = false;
    clearInterval(pingTimer);
    renderTopbar();
    if (state.token) setTimeout(connectWS, wsDelay);
    wsDelay = Math.min(wsDelay * 2, 15000);
  };
}

function onEvent(ev) {
  switch (ev.type) {
    case "ready":
      state.online = true;
      wsDelay = 1000;
      renderTopbar();
      pingTimer = setInterval(() => ws?.readyState === 1 && ws.send('{"type":"ping"}'), 25000);
      break;
    case "message":
      if (ev.conversation_id === state.convId) {
        if (ev.message?.role === "assistant") state.streamText = "";
        const i = state.messages.findIndex((m) => m.id === ev.message.id);
        if (i >= 0) state.messages[i] = ev.message; else state.messages.push(ev.message);
        renderTimeline();
      }
      break;
    case "assistant_chunk":
      if (ev.conversation_id === state.convId && ev.token) {
        state.streamText += ev.token;
        renderTimeline();
      }
      break;
    case "assistant_status":
      if (ev.conversation_id === state.convId) {
        state.status = ev.status;
        if (ev.status === "idle") state.streamText = "";
        renderTimeline();
        renderComposer();
      }
      break;
    case "task":
      state.tasks.set(ev.task.id, ev.task);
      if (ev.task.status === "succeeded") {
        if (ev.task.tool === "media_control" && typeof ev.task.result?.playing === "boolean") {
          state.mediaPlaying = ev.task.result.playing;
          renderDeck();
        } else if (ev.task.tool === "media_control" && ev.task.result?.action === "mute") {
          state.muted = !state.muted;
          renderDeck();
        } else if (ev.task.tool === "set_volume" && typeof ev.task.result?.level === "number") {
          state.volume = ev.task.result.level;
          state.muted = ev.task.result.level === 0;
          renderDeck();
        } else if (["open_app", "close_app", "spotify_play", "open_spotify"].includes(ev.task.tool)) {
          setTimeout(refreshMediaStatus, 1200);
        } else if (ev.task.tool === "spotify_play" && !ev.task.params?.queue) {
          state.mediaPlaying = true;
          renderDeck();
        } else if (ev.task.tool === "system_toggle" && ev.task.result?.setting === "dark_mode") {
          state.darkMode = !!ev.task.result.enabled;
          renderDeck();
        } else if (ev.task.tool === "system_toggle" && ev.task.result?.setting === "bluetooth") {
          state.bluetoothOn = !!ev.task.result.enabled;
          renderDeck();
        } else if (ev.task.tool === "system_toggle" && ev.task.result?.setting === "wifi") {
          state.wifiOn = !!ev.task.result.enabled;
          renderDeck();
        } else if (ev.task.tool === "keep_awake" && typeof ev.task.result?.enabled === "boolean") {
          state.keepAwake = ev.task.result.enabled;
          renderDeck();
        }
      }
      if (state.page === "chat" && ev.task.conversation_id === state.convId) renderTimeline();
      if (state.page === "tasks") renderPage();
      renderNav();
      break;
    case "approval":
      state.tasks.set(ev.task.id, ev.task);
      toast(`Approval required: ${ev.task.summary}`);
      renderNav();
      if (state.page === "chat") renderTimeline();
      break;
    case "device":
      loadDevices().then(() => { renderTopbar(); if (state.page === "devices") renderPage(); });
      break;
    case "settings":
      state.settings = ev.settings;
      renderTopbar();
      break;
  }
}

// ---------------------------------------------------------------- data
async function loadConversations() { state.conversations = await api("/api/conversations"); }
async function loadDevices() { state.devices = await api("/api/devices"); }
let mediaTimer = null;
async function refreshMediaStatus() {
  if (!state.token) return;
  try {
    const res = await api("/api/media/status");
    const nextActive = Boolean(res && res.active);
    const nextPlaying = (typeof res?.playing === "boolean") ? res.playing : state.mediaPlaying;
    if (nextActive !== state.mediaActive || nextPlaying !== state.mediaPlaying) {
      state.mediaActive = nextActive;
      state.mediaPlaying = nextPlaying;
      if (!nextActive) state.queueOpen = false;
      renderDeck();
    }
  } catch { /* ignore when offline */ }
}
async function loadTasks() {
  const rows = await api("/api/tasks?limit=120");
  state.tasks = new Map(rows.map((t) => [t.id, t]));
}
async function openConversation(cid) {
  state.convId = cid;
  localStorage.setItem(CONV_KEY, cid);
  const data = await api(`/api/conversations/${cid}`);
  state.messages = data.messages || [];
  for (const t of data.tasks || []) state.tasks.set(t.id, t);
  renderConvPicker();
  renderTimeline();
}
async function newConversation() {
  const c = await api("/api/conversations", { method: "POST" });
  state.conversations.unshift(c);
  await openConversation(c.id);
}
async function sendText(text) {
  const clean = text.trim();
  if (!clean) return;
  if (!state.convId) await newConversation();
  try {
    await api(`/api/conversations/${state.convId}/messages`, { method: "POST", body: { text: clean } });
  } catch (ex) { toast(ex.message, true); }
}

// ---------------------------------------------------------------- shell
function renderShell() {
  const app = $("#app");
  app.className = "app";
  app.replaceChildren(
    el("header", { class: "topbar", id: "topbar" }),
    el("main", { id: "main" }),
    el("nav", { class: "nav", id: "nav" }),
  );
  renderTopbar();
  renderNav();
  renderPage();
  refreshMediaStatus();
  if (!mediaTimer) {
    mediaTimer = setInterval(() => {
      if (document.visibilityState === "visible") refreshMediaStatus();
    }, 20000);
  }
}

function renderTopbar() {
  const bar = $("#topbar");
  if (!bar) return;
  const name = state.settings.assistant_name || "Tinsel";
  const agents = state.devices.filter((d) => d.kind === "agent");
  const onlineCount = agents.filter((d) => d.online).length;
  const statusText = !state.online ? "Reconnecting"
    : agents.length ? `${onlineCount}/${agents.length} online` : "No computer";
  bar.replaceChildren(
    el("div", { class: "brand" },
      el("div", { class: "brand-mark", text: name.slice(0, 2).toUpperCase() }),
      el("div", { class: "brand-text" },
        el("strong", { text: name }),
        el("span", { text: "Tinsel Connect" }))),
    el("div", { class: "spacer" }),
    el("div", { class: "status-pill" },
      el("span", { class: "dot " + (state.online && onlineCount ? "on" : "off") }),
      el("span", { text: statusText })));
}

function renderNav() {
  const nav = $("#nav");
  if (!nav) return;
  const pending = [...state.tasks.values()].filter((t) => t.status === "awaiting_approval").length;
  const items = [
    ["chat", "Chat", "chat"],
    ["tasks", "Activity", "tasks", pending],
    ["devices", "Devices", "devices"],
    ["settings", "Settings", "settings"],
  ];
  nav.replaceChildren(...items.map(([id, label, ic, badge]) => el("button", {
    type: "button",
    "aria-current": state.page === id ? "page" : null,
    onclick: () => { state.page = id; renderNav(); renderPage(); },
  }, icon(ic), el("span", { text: label }), badge ? el("span", { class: "badge", text: String(badge) }) : null)));
}

function renderPage() {
  const main = $("#main");
  if (!main) return;
  if (state.page === "chat") renderChat(main);
  else if (state.page === "tasks") renderTasks(main);
  else if (state.page === "devices") renderDevices(main);
  else renderSettings(main);
}

// ---------------------------------------------------------------- chat + control deck
const PROMPTS = [
  "Take a screenshot of my laptop",
  "List open windows",
  "Play the latest video on my laptop",
  "Organise my Downloads folder",
];

function renderChat(main) {
  const isMobile = /iPhone|iPad|Android/i.test(navigator.userAgent);
  const standalone = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone;
  const showTip = isMobile && !standalone && !localStorage.getItem(PWA_TIP_KEY);
  const tipBanner = showTip ? el("div", {
    class: "row small",
    style: "padding:8px 14px;background:var(--surface-2);border-bottom:1px solid var(--border)",
  },
  el("span", { class: "grow muted", text: "Tip: Tap Share → Add to Home Screen for full-screen app mode & push notifications." }),
  el("button", {
    type: "button", class: "btn ghost sm", text: "Dismiss",
    onclick: (e) => { localStorage.setItem(PWA_TIP_KEY, "1"); e.currentTarget.parentElement.remove(); },
  })) : null;
  main.replaceChildren(el("div", { class: "chat" },
    el("div", { class: "chat-header", id: "conv-picker" }),
    tipBanner,
    el("div", { class: "chat-scroll", id: "chat-scroll" }, el("div", { class: "chat-inner", id: "timeline" })),
    el("div", { class: "deck", id: "deck" }),
    el("div", { class: "composer-wrap" },
      el("form", { class: "composer", id: "composer", onsubmit: (e) => { e.preventDefault(); submitComposer(); } })),
  ));
  renderConvPicker();
  renderDeck();
  renderTimeline();
  renderComposer(true);
}

function renderConvPicker() {
  const box = $("#conv-picker");
  if (!box) return;
  const sel = el("select", { onchange: (e) => openConversation(e.target.value) },
    ...(state.convId ? [] : [el("option", { text: "New conversation", selected: true })]),
    ...state.conversations.map((c) => el("option", { value: c.id, selected: c.id === state.convId, text: c.title })));
  box.replaceChildren(sel, el("button", { class: "btn sm", type: "button", onclick: newConversation, text: "New chat" }));
}

function renderDeck() {
  const deck = $("#deck");
  if (!deck) return;
  const paused = state.mediaPlaying === false;
  const vol = el("input", {
    type: "range", min: "0", max: "100", step: "5", value: String(state.volume),
    "aria-label": "Volume",
    onchange: (e) => {
      state.volume = Number(e.target.value);
      sendText(`Set volume to ${state.volume}%`);
    },
  });
  deck.replaceChildren(...[el("div", { class: "deck-inner" },
    state.mediaActive ? el("div", { class: "ctrl-group" },
      el("button", { type: "button", class: "ctrl-btn", title: "Previous track", onclick: () => sendText("Previous song") }, icon("prev")),
      el("button", {
        type: "button", class: "ctrl-btn",
        onclick: () => { state.mediaPlaying = paused; renderDeck(); sendText(paused ? "Resume the music" : "Pause the music"); },
      }, icon(paused ? "play" : "pause"), el("span", { text: paused ? "Play" : "Pause" })),
      el("button", { type: "button", class: "ctrl-btn", title: "Next track", onclick: () => sendText("Next song") }, icon("next")),
      el("button", {
        type: "button", class: "ctrl-btn" + (state.queueOpen ? " active" : ""),
        title: "Spotify queue",
        onclick: (e) => {
          e.stopPropagation();
          state.powerMenuOpen = false;
          state.queueOpen = !state.queueOpen;
          renderDeck();
          if (state.queueOpen) loadQueue();
        },
      }, icon("queue"), el("span", { text: "Queue" }))) : null,
    el("div", { class: "vol-wrap" },
      el("button", {
        type: "button", class: "ctrl-btn" + (state.muted ? " active" : ""),
        title: state.muted ? "Unmute" : "Mute",
        onclick: () => { state.muted = !state.muted; renderDeck(); sendText(state.muted ? "Mute" : "Unmute"); },
      }, icon(state.muted ? "volumeX" : "volume")),
      el("button", {
        type: "button", class: "ctrl-btn", title: "Volume down", "aria-label": "Volume down",
        onclick: () => {
          state.volume = Math.max(0, state.volume - 5);
          state.muted = state.volume === 0;
          renderDeck();
          sendText(`Set volume to ${state.volume}%`);
        },
        text: "−",
      }),
      vol,
      el("button", {
        type: "button", class: "ctrl-btn", title: "Volume up", "aria-label": "Volume up",
        onclick: () => {
          state.volume = Math.min(100, state.volume + 5);
          state.muted = false;
          renderDeck();
          sendText(`Set volume to ${state.volume}%`);
        },
        text: "+",
      })),
    el("div", { class: "ctrl-group" },
      el("button", { type: "button", class: "ctrl-btn", onclick: () => sendText("Take a screenshot") }, icon("camera"), el("span", { text: "Screen" })),
      el("button", { type: "button", class: "ctrl-btn", onclick: () => sendText("Read clipboard") }, icon("clipboard"), el("span", { text: "Clipboard" })),
      el("button", {
        type: "button", class: "ctrl-btn" + (state.darkMode ? " active" : ""),
        onclick: () => { const next = !state.darkMode; state.darkMode = next; renderDeck(); sendText(next ? "Turn on dark mode" : "Turn off dark mode"); },
      }, icon(state.darkMode ? "sun" : "moon"), el("span", { text: state.darkMode ? "Light" : "Dark" })),
      el("button", {
        type: "button", class: "ctrl-btn" + (state.keepAwake ? " active" : ""),
        onclick: () => { const next = !state.keepAwake; state.keepAwake = next; renderDeck(); sendText(next ? "Keep my laptop awake" : "Allow sleep"); },
      }, icon("zap"), el("span", { text: state.keepAwake ? "Awake" : "Sleep OK" })),
      el("button", {
        type: "button", class: "ctrl-btn" + (state.bluetoothOn ? " active" : ""),
        title: "Toggle Bluetooth",
        onclick: () => { const next = !state.bluetoothOn; state.bluetoothOn = next; renderDeck(); sendText(next ? "Turn on bluetooth" : "Turn off bluetooth"); },
      }, icon("bluetooth"), el("span", { text: "Bluetooth" })),
      el("button", { type: "button", class: "ctrl-btn", onclick: () => sendText("Lock my laptop") }, icon("lock"), el("span", { text: "Lock" })),
      el("button", {
        type: "button", class: "ctrl-btn" + (state.powerMenuOpen ? " active" : ""),
        title: "Power options",
        onclick: (e) => { e.stopPropagation(); state.powerMenuOpen = !state.powerMenuOpen; renderDeck(); },
      }, icon("power"), el("span", { text: "Power" }), icon("chevronDown")))),
    state.powerMenuOpen ? el("div", { class: "power-menu", onclick: (e) => e.stopPropagation() },
      el("button", {
        type: "button",
        onclick: () => { state.powerMenuOpen = false; renderDeck(); sendText("Put my laptop to sleep"); },
      }, icon("moon"), el("span", { text: "Sleep" })),
      el("button", {
        type: "button", class: "danger-item",
        onclick: () => { state.powerMenuOpen = false; renderDeck(); sendText("Shut down my laptop"); },
      }, icon("power"), el("span", { text: "Shut down" }))) : null,
    state.queueOpen ? renderQueuePanel() : null].filter(Boolean));
}

async function loadQueue() {
  state.queueLoading = true;
  renderDeck();
  try {
    state.queueData = await api("/api/spotify/queue");
  } catch (ex) {
    state.queueData = { error: ex.message };
  }
  state.queueLoading = false;
  renderDeck();
}

function renderQueuePanel() {
  const q = state.queueData;
  const addIn = el("input", { type: "text", placeholder: "Add a song to queue..." });
  const addForm = el("form", {
    class: "row",
    onsubmit: async (e) => {
      e.preventDefault();
      const text = addIn.value.trim();
      if (!text) return;
      addIn.value = "";
      try {
        const res = await api("/api/spotify/queue", { method: "POST", body: { text } });
        toast(res.summary || "Added to queue.");
        loadQueue();
      } catch (ex) { toast(ex.message, true); }
    },
  }, addIn, el("button", { class: "btn primary sm", type: "submit", text: "Add" }));

  const body = el("div", { class: "queue-list" });
  if (state.queueLoading && !q) {
    body.append(el("div", { class: "row muted small" }, el("span", { class: "spinner" }), "Loading queue..."));
  } else if (q?.error) {
    body.append(el("div", { class: "muted small", text: q.error }));
  } else if (q) {
    if (q.current?.label) {
      body.append(el("div", { class: "queue-item" },
        el("span", { class: "num", text: "Now" }),
        el("div", { class: "grow ellipsis" }, el("strong", { text: q.current.name }),
          q.current.artists ? el("span", { class: "muted", text: ` · ${q.current.artists}` }) : null)));
    }
    const items = q.items || [];
    if (!items.length) {
      body.append(el("div", { class: "muted small", text: "No upcoming tracks in queue." }));
    } else {
      items.forEach((item, idx) => {
        body.append(el("div", { class: "queue-item" },
          el("span", { class: "num", text: String(idx + 1) }),
          el("div", { class: "grow ellipsis" }, el("span", { text: item.name }),
            item.artists ? el("span", { class: "muted", text: ` · ${item.artists}` }) : null),
          item.uri ? el("button", {
            type: "button", class: "btn ghost sm", title: "Play now",
            onclick: async () => {
              try {
                await api("/api/spotify/play", { method: "POST", body: { text: item.uri } });
                toast(`Playing ${item.name}`);
                setTimeout(loadQueue, 800);
              } catch (ex) { toast(ex.message, true); }
            },
          }, icon("play")) : null));
      });
    }
  }
  return el("div", { class: "queue-panel", onclick: (e) => e.stopPropagation() },
    el("div", { class: "row" },
      el("div", { class: "title grow", text: "Spotify Queue" }),
      el("button", { type: "button", class: "btn ghost sm", text: "Refresh", onclick: loadQueue }),
      el("button", { type: "button", class: "btn ghost sm", text: "Close", onclick: () => { state.queueOpen = false; renderDeck(); } })),
    addForm,
    body,
    el("div", { class: "muted", style: "font-size:11px", text: "Tap Play to jump to any track. (Spotify's API does not allow reordering queued tracks.)" }));
}

document.addEventListener("click", () => {
  if (state.powerMenuOpen || state.queueOpen) {
    state.powerMenuOpen = false;
    state.queueOpen = false;
    renderDeck();
  }
});

function submitComposer() {
  const ta = $("#composer textarea");
  if (!ta) return;
  const text = ta.value;
  ta.value = "";
  ta.style.height = "";
  sendText(text);
}

function renderComposer(fresh = false) {
  const form = $("#composer");
  if (!form) return;
  const busy = ["thinking", "working"].includes(state.status);
  const rec = !!state.voice.recorder;
  let ta = $("textarea", form);
  if (!ta || fresh) {
    ta = el("textarea", {
      rows: "1", placeholder: `Message ${state.settings.assistant_name || "Tinsel"}...`,
      onkeydown: (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submitComposer(); } },
      oninput: (e) => { e.target.style.height = ""; e.target.style.height = Math.min(e.target.scrollHeight, 130) + "px"; },
    });
  }
  const mic = el("button", { type: "button", class: "icon-btn" + (rec ? " rec" : ""), "aria-label": "Voice", onclick: toggleVoice }, icon("mic"));
  const act = busy
    ? el("button", { type: "button", class: "icon-btn", "aria-label": "Stop", onclick: () => api(`/api/conversations/${state.convId}/stop`, { method: "POST" }) }, icon("stop"))
    : el("button", { type: "submit", class: "icon-btn send", "aria-label": "Send" }, icon("send"));
  form.replaceChildren(mic, ta, act);
}

async function toggleVoice() {
  if (state.voice.recorder) { state.voice.recorder.stop(); return; }
  if (!navigator.mediaDevices?.getUserMedia) { toast("Microphone unavailable in this browser.", true); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const rec = new MediaRecorder(stream);
    state.voice.chunks = [];
    state.voice.recorder = rec;
    rec.ondataavailable = (e) => e.data.size && state.voice.chunks.push(e.data);
    rec.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      state.voice.recorder = null;
      renderComposer();
      const blob = new Blob(state.voice.chunks, { type: rec.mimeType || "audio/webm" });
      if (blob.size < 800) return;
      try {
        const res = await api("/api/voice/transcribe", { method: "POST", headers: { "Content-Type": blob.type }, body: blob });
        if (res.text) sendText(res.text);
      } catch (ex) { toast(ex.message, true); }
    };
    rec.start();
    renderComposer();
  } catch (ex) { toast(ex.message, true); }
}

function renderTimeline() {
  const tl = $("#timeline");
  if (!tl) return;
  const items = [];
  for (const m of state.messages) {
    if ((m.role === "user" || m.role === "assistant") && m.content) items.push({ t: m.created_at, kind: "msg", m });
  }
  for (const t of state.tasks.values()) {
    if (t.conversation_id === state.convId) items.push({ t: t.created_at, kind: "task", task: t });
  }
  items.sort((a, b) => a.t - b.t);
  if (!items.length) {
    const name = state.settings.assistant_name || "Tinsel";
    tl.replaceChildren(el("div", { class: "welcome" },
      el("h1", { text: `${name} is ready` }),
      el("p", { text: "Control your computer, open apps and games, manage files, or ask a question." }),
      el("div", { class: "prompt-grid" }, ...PROMPTS.map((p) => el("button", { class: "prompt-btn", type: "button", text: p, onclick: () => sendText(p) })))));
    return;
  }
  const nodes = items.map((it) => it.kind === "msg"
    ? el("div", { class: `msg ${it.m.role}` }, el("div", { class: "bubble", text: it.m.content }))
    : taskCard(it.task));
  if (state.streamText) {
    nodes.push(el("div", { class: "msg assistant" }, el("div", { class: "bubble", text: state.streamText })));
  } else if (["thinking", "working"].includes(state.status)) {
    nodes.push(el("div", { class: "msg assistant" }, el("div", { class: "bubble row" }, el("span", { class: "spinner" }), el("span", { class: "muted small", text: "Working..." }))));
  }
  const scroller = $("#chat-scroll");
  tl.replaceChildren(...nodes);
  scroller.scrollTop = scroller.scrollHeight;
}

function taskCard(t) {
  const r = t.result || {};
  const live = ["queued", "running"].includes(t.status);
  const card = el("div", { class: `task-card ${t.status}` },
    el("div", { class: "row" },
      live ? el("span", { class: "spinner" }) : null,
      el("div", { class: "grow" },
        el("div", { class: "title", text: t.summary }),
        el("div", { class: "muted small", text: [t.device_name, timeAgo(t.created_at)].filter(Boolean).join(" · ") })),
      el("span", { class: `pill ${t.status}`, text: t.status.replaceAll("_", " ") })));
  if (t.status === "awaiting_approval") {
    card.append(el("div", { class: "btn-row" },
      el("button", { class: "btn primary sm", type: "button", onclick: () => decide(t.id, "approve"), text: "Approve" }),
      el("button", { class: "btn danger sm", type: "button", onclick: () => decide(t.id, "reject"), text: "Decline" })));
  }
  if (t.error && t.status !== "succeeded") card.append(el("div", { class: "muted small", text: t.error }));
  for (const f of r.shared_files || []) {
    const href = `${BASE}${f.url}`;
    if (f.mime?.startsWith("image/")) card.append(el("a", { href, target: "_blank" }, el("img", { class: "shot", src: href, alt: f.name })));
    else card.append(el("div", { class: "btn-row" }, el("a", { class: "btn sm", href: `${href}&download=1`, text: `Download ${f.name}` })));
  }
  if (r.output_tail && t.status !== "succeeded") card.append(el("pre", { class: "out", text: r.output_tail }));
  return card;
}

async function decide(id, verb) {
  try {
    const t = await api(`/api/tasks/${id}/${verb}`, { method: "POST" });
    state.tasks.set(t.id, t);
    renderNav();
    renderPage();
  } catch (ex) { toast(ex.message, true); }
}

// ---------------------------------------------------------------- activity / schedules / files
async function renderTasks(main) {
  const seg = el("div", { class: "segmented" },
    ...[["tasks", "Tasks"], ["schedules", "Schedules"], ["files", "Files"]].map(([id, label]) =>
      el("button", { type: "button", "aria-pressed": String(state.taskTab === id), onclick: () => { state.taskTab = id; renderPage(); }, text: label })));
  const body = el("div");
  main.replaceChildren(el("div", { class: "page" }, el("div", { class: "narrow" }, el("h2", { text: "Activity" }), seg, body)));
  if (state.taskTab === "tasks") {
    const all = [...state.tasks.values()].sort((a, b) => b.created_at - a.created_at);
    body.append(...(all.length ? all.map(taskCard) : [el("div", { class: "empty", text: "No tasks yet." })]));
  } else if (state.taskTab === "schedules") {
    const promptIn = el("input", { type: "text", placeholder: "Reminder or command" });
    const minsIn = el("input", { type: "number", min: "1", placeholder: "Delay (minutes)" });
    const dailyIn = el("input", { type: "text", placeholder: "Or daily HH:MM" });
    body.append(el("form", { class: "card", onsubmit: async (e) => {
      e.preventDefault();
      const payload = { prompt: promptIn.value.trim(), kind: "reminder" };
      if (dailyIn.value.trim()) payload.daily_time = dailyIn.value.trim();
      else if (minsIn.value) payload.delay_minutes = Number(minsIn.value);
      try { await api("/api/schedules", { method: "POST", body: payload }); toast("Schedule added."); renderPage(); }
      catch (ex) { toast(ex.message, true); }
    } }, el("div", { class: "title", text: "New schedule" }), el("div", { class: "btn-row" }, promptIn),
    el("div", { class: "btn-row" }, minsIn, dailyIn),
    el("div", { class: "btn-row" }, el("button", { class: "btn primary sm", type: "submit", text: "Create" }))));
    const list = await api("/api/schedules");
    body.append(...(list.length ? list.map((s) => el("div", { class: "card row" },
      el("div", { class: "grow" }, el("div", { class: "title", text: s.prompt }), el("div", { class: "muted small", text: `Next: ${s.run_at_iso}` })),
      el("button", { class: "btn ghost sm", onclick: async () => { await api(`/api/schedules/${s.id}`, { method: "DELETE" }); renderPage(); }, text: "Remove" })))
      : [el("div", { class: "empty", text: "No active schedules." })]));
  } else {
    const folderSel = el("select", {}, ...["Downloads", "Desktop", "Documents", "Pictures"].map((f) => el("option", { value: f, text: f })));
    const fileIn = el("input", { type: "file" });
    body.append(el("div", { class: "card" },
      el("div", { class: "title", text: "Send file to computer" }),
      el("div", { class: "btn-row" }, fileIn, folderSel,
        el("button", { class: "btn primary sm", type: "button", text: "Upload", onclick: async () => {
          const f = fileIn.files?.[0];
          if (!f) { toast("Select a file first.", true); return; }
          try {
            const resp = await fetch(`${BASE}/api/files/upload?filename=${encodeURIComponent(f.name)}&folder=${encodeURIComponent(folderSel.value)}`, {
              method: "POST", headers: { Authorization: `Bearer ${state.token}`, "Content-Type": f.type || "application/octet-stream" }, body: f,
            });
            const out = await resp.json();
            if (!resp.ok) throw new Error(out.detail || resp.statusText);
            toast(out.device_saved ? `Saved ${f.name} to ${folderSel.value}.` : "Uploaded.");
            renderPage();
          } catch (ex) { toast(ex.message, true); }
        } }))));
    const files = await api("/api/files");
    body.append(...(files.length ? files.map((f) => el("div", { class: "card row" },
      el("div", { class: "grow" }, el("div", { class: "title ellipsis", text: f.name }), el("div", { class: "muted small", text: `${Math.ceil(f.size / 1024)} KB · ${timeAgo(f.created_at)}` })),
      el("a", { class: "btn sm", href: `${BASE}${f.url}&download=1`, text: "Download" }),
      el("button", { class: "btn ghost sm", onclick: async () => { await api(`/api/files/${f.id}`, { method: "DELETE" }); renderPage(); }, text: "Delete" })))
      : [el("div", { class: "empty", text: "No shared files yet." })]));
  }
}

// ---------------------------------------------------------------- devices & settings
async function renderDevices(main) {
  await loadDevices().catch(() => {});
  const box = el("div", { class: "narrow" }, el("h2", { text: "Devices" }));
  for (const d of state.devices) {
    const on = d.kind === "agent" ? d.online : d.this_device;
    box.append(el("div", { class: "card row" },
      el("span", { class: "dot " + (on ? "on" : "off") }),
      el("div", { class: "grow" },
        el("div", { class: "title", text: d.name + (d.this_device ? " (this device)" : "") }),
        el("div", { class: "muted small", text: [d.kind === "agent" ? "Computer" : "Phone", d.platform].filter(Boolean).join(" · ") })),
      el("button", { class: "btn danger sm", onclick: async () => {
        if (!confirm(`Remove ${d.name}?`)) return;
        await api(`/api/devices/${d.id}`, { method: "DELETE" });
        if (d.this_device) signOut(); else renderPage();
      }, text: "Remove" })));
  }
  main.replaceChildren(el("div", { class: "page" }, box));
}

function b64UrlToUint8(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

function renderSettings(main) {
  const s = state.settings;
  const name = el("input", { type: "text", maxlength: "30", value: s.assistant_name || "Tinsel" });
  const user = el("input", { type: "text", maxlength: "60", value: s.user_name || "" });
  const persona = el("textarea", { rows: "2", maxlength: "1000", placeholder: "Optional tone/personality" });
  persona.value = s.persona || "";
  const trusted = new Set(s.trusted_tools || []);
  const trustBoxes = (s.trustable_tools || []).map((t) => {
    const cb = el("input", { type: "checkbox", checked: trusted.has(t.name), value: t.name });
    return el("label", { class: "row small", style: "margin:6px 0;align-items:flex-start" },
      cb, el("span", {}, el("strong", { text: t.name.replaceAll("_", " ") }), el("span", { class: "muted", text: " — " + t.description })));
  });

  const form = el("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    try {
      state.settings = await api("/api/settings", { method: "PUT", body: {
        assistant_name: name.value.trim() || "Tinsel",
        user_name: user.value.trim(),
        persona: persona.value.trim(),
        trusted_tools: trustBoxes.map((l) => $("input", l)).filter((c) => c.checked).map((c) => c.value),
      } });
      toast("Settings saved.");
      renderTopbar();
    } catch (ex) { toast(ex.message, true); }
  } },
  el("label", { class: "field" }, el("span", { text: "Assistant name" }), name),
  el("label", { class: "field" }, el("span", { text: "Your name" }), user),
  el("label", { class: "field" }, el("span", { text: "Personality" }), persona),
  trustBoxes.length ? el("div", { class: "field" }, el("span", { text: "Trusted actions (run without asking)" }), ...trustBoxes) : null,
  el("div", { class: "btn-row" }, el("button", { class: "btn primary sm", type: "submit", text: "Save settings" })));

  // Spotify card
  const sp = s.spotify || {};
  const spId = el("input", { type: "text", maxlength: "32", placeholder: "Spotify Client ID (32 chars)", value: s.spotify_client_id || "" });
  const spotifyCard = el("div", { class: "card" },
    el("div", { class: "title", text: sp.connected ? "Spotify (Connected)" : "Spotify" }),
    el("p", { class: "muted small", text: `Redirect URI: ${location.origin}${BASE}/api/spotify/callback` }),
    el("label", { class: "field" }, el("span", { text: "Client ID" }), spId),
    el("div", { class: "btn-row" },
      el("button", { class: "btn primary sm", type: "button", text: sp.connected ? "Reconnect" : "Connect Spotify", onclick: async () => {
        const id = spId.value.trim().toLowerCase();
        if (!/^[0-9a-f]{32}$/.test(id)) { toast("Enter a valid 32-character Client ID.", true); return; }
        try {
          state.settings = await api("/api/settings", { method: "PUT", body: { spotify_client_id: id } });
          const out = await api("/api/spotify/login", { method: "POST", body: { origin: location.origin } });
          location.href = out.url;
        } catch (ex) { toast(ex.message, true); }
      } }),
      sp.connected ? el("button", { class: "btn ghost sm", type: "button", text: "Disconnect", onclick: async () => {
        await api("/api/spotify/disconnect", { method: "POST" });
        state.settings = await api("/api/settings");
        renderPage();
      } }) : null));

  // Push notifications card
  const pushSupported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const pushCard = el("div", { class: "card" },
    el("div", { class: "title", text: "Push notifications" }),
    el("p", { class: "muted small", text: pushSupported
      ? "Receive reminders and approval alerts even when the app is closed."
      : "Add this app to your iPhone Home Screen (iOS 16.4+) to enable push notifications." }),
    pushSupported ? el("div", { class: "btn-row" },
      el("button", { class: "btn primary sm", type: "button", text: "Enable notifications", onclick: async () => {
        try {
          const perm = await Notification.requestPermission();
          if (perm !== "granted") { toast("Notification permission denied.", true); return; }
          const { public_key } = await api("/api/push/vapid-key");
          const reg = await navigator.serviceWorker.ready;
          const sub = (await reg.pushManager.getSubscription()) || await reg.pushManager.subscribe({
            userVisibleOnly: true, applicationServerKey: b64UrlToUint8(public_key),
          });
          const j = sub.toJSON();
          await api("/api/push/subscribe", { method: "POST", body: { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth } });
          toast("Push notifications enabled.");
        } catch (ex) { toast(ex.message, true); }
      } }),
      el("button", { class: "btn sm", type: "button", text: "Send test", onclick: async () => {
        try {
          const r = await api("/api/push/test", { method: "POST" });
          toast(r.sent ? "Test notification sent." : "No subscribed devices yet.", !r.sent);
        } catch (ex) { toast(ex.message, true); }
      } })) : null);

  // Backup & semantic memory card
  const backupCard = el("div", { class: "card" },
    el("div", { class: "title", text: "Backup & Data" }),
    el("div", { class: "btn-row" },
      el("button", { class: "btn sm", type: "button", text: "Download backup", onclick: async () => {
        try {
          const resp = await fetch(`${BASE}/api/backup`, { headers: { Authorization: `Bearer ${state.token}` } });
          if (!resp.ok) throw new Error("Backup failed");
          const a = document.createElement("a");
          a.href = URL.createObjectURL(await resp.blob());
          a.download = "tinsel-connect-backup.db";
          a.click();
          toast("Backup downloaded.");
        } catch (ex) { toast(ex.message, true); }
      } }),
      el("button", { class: "btn ghost sm", type: "button", text: "Index memories", onclick: async () => {
        try {
          const r = await api("/api/memories/reindex", { method: "POST" });
          toast(r.available ? `Indexed ${r.indexed} memories.` : "Pull 'nomic-embed-text' in Ollama to enable semantic search.");
        } catch (ex) { toast(ex.message, true); }
      } })));

  main.replaceChildren(el("div", { class: "page" }, el("div", { class: "narrow" },
    el("h2", { text: "Settings" }), form, spotifyCard, pushCard, backupCard,
    el("div", { class: "card row" },
      el("div", { class: "grow" }, el("div", { class: "title", text: "Sign out" }), el("div", { class: "muted small", text: "Disconnect this phone from your computer." })),
      el("button", { class: "btn danger sm", onclick: () => signOut(), text: "Sign out" })))));
}

// ---------------------------------------------------------------- boot
async function boot() {
  // Capture optional E2EE key from URL fragment (#k=...) without sending it to any server
  if (location.hash.startsWith("#k=")) {
    const k = location.hash.slice(3).trim();
    if (k.length >= 20) localStorage.setItem(E2EE_KEY, k);
    history.replaceState({}, "", location.pathname + location.search);
  }
  // QR code auto-pairing: ?pair=XXXX-XXXX redeems automatically on first visit
  const params = new URLSearchParams(location.search);
  const autoCode = params.get("pair");
  if (autoCode && !state.token) {
    history.replaceState({}, "", location.pathname);
    try { await redeemCode(autoCode); return; }
    catch (ex) { renderPairing(ex.message); return; }
  }
  if (!state.token) { renderPairing(); return; }
  try {
    state.me = await api("/api/me");
  } catch (ex) {
    if (ex.message !== "unauthorised") renderPairing("Could not reach your computer.");
    return;
  }
  state.settings = state.me.settings || {};
  await Promise.allSettled([loadConversations(), loadDevices(), loadTasks()]);
  if (state.convId && state.conversations.some((c) => c.id === state.convId)) {
    await openConversation(state.convId);
  } else if (state.conversations[0]) {
    await openConversation(state.conversations[0].id);
  }
  renderShell();
  connectWS();
}

if ("serviceWorker" in navigator && !BASE) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
boot();
