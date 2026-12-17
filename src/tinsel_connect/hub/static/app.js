// Tinsel Connect web app (installable PWA). No framework, no build step: the hub
// serves this file directly. All text from the hub is inserted with textContent,
// never innerHTML, because messages can contain web page content.

const $ = (sel, root = document) => root.querySelector(sel);
const TOKEN_KEY = "tinsel.token";
const CONV_KEY = "tinsel.conversation";

const state = {
  token: localStorage.getItem(TOKEN_KEY),
  me: null,
  settings: {},
  page: "chat",
  conversations: [],
  convId: localStorage.getItem(CONV_KEY),
  messages: [],
  tasks: new Map(),
  devices: [],
  status: "idle",
  online: false,
  memFilter: "all",
  taskTab: "tasks",
  voice: { recorder: null, chunks: [], recognition: null, phoneFallback: false },
};

// ---------------------------------------------------------------- helpers
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

const ICONS = {
  chat: "M4 5h16v11H8l-4 4z",
  tasks: "M9 6h11M9 12h11M9 18h11M4 6l1 1 2-2M4 12l1 1 2-2M4 18l1 1 2-2",
  devices: "M3 5h14v10H3zM1 19h18M19 9h4v10h-4z",
  memory: "M12 3a7 7 0 0 0-4 12.7V19h8v-3.3A7 7 0 0 0 12 3zM9 22h6",
  settings: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 1v3M12 20v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M1 12h3M20 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1",
  mic: "M12 2a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3zM5 11a7 7 0 0 0 14 0M12 18v4",
  send: "M3 11l18-8-8 18-2-8z",
  stop: "M7 7h10v10H7z",
  plus: "M12 5v14M5 12h14",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", ICONS[name]);
  svg.append(p);
  return svg;
}

function toast(text, bad = false) {
  const t = el("div", { class: "toast" + (bad ? " bad" : ""), text });
  $("#toasts").append(t);
  setTimeout(() => t.remove(), 4500);
}

function timeAgo(ts) {
  if (!ts) return "never";
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

function linkify(text) {
  const out = [];
  const re = /https?:\/\/[^\s<>"')]+/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    out.push(text.slice(last, m.index));
    out.push(el("a", { href: m[0], target: "_blank", rel: "noopener noreferrer", text: m[0] }));
    last = m.index + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  let body = opts.body;
  if (body && !(body instanceof Blob) && typeof body !== "string") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const resp = await fetch(path, { method: opts.method || "GET", headers, body });
  if (resp.status === 401 && path !== "/api/pair") {
    signOut("This device's access was removed. Pair it again.");
    throw new Error("unauthorised");
  }
  const data = resp.headers.get("content-type")?.includes("json") ? await resp.json() : null;
  if (!resp.ok) {
    const err = new Error((data && data.detail) || `Error ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

function applyTheme(name) {
  const isNova = (name || "").trim().toLowerCase() === "nova";
  if (isNova) document.documentElement.dataset.theme = "nova";
  else delete document.documentElement.dataset.theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", isNova ? "#1a1118" : "#0B1F4D");
}

function signOut(reason) {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(CONV_KEY);
  state.token = null;
  if (ws) ws.close();
  renderPairing(reason);
}

// ---------------------------------------------------------------- pairing
function renderPairing(message) {
  const input = el("input", { type: "text", autocomplete: "one-time-code", maxlength: "9",
    placeholder: "ABCD-EFGH", "aria-label": "Pairing code", autocapitalize: "characters" });
  const err = el("div", { class: "error", role: "alert" }, message || "");
  const btn = el("button", { class: "btn primary", type: "submit", text: "Pair this device" });
  const form = el("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      btn.disabled = true;
      err.textContent = "";
      try {
        const platform = /iPhone|iPad/.test(navigator.userAgent) ? "iOS" :
          /Android/.test(navigator.userAgent) ? "Android" : "Browser";
        const data = await api("/api/pair", { method: "POST", body: { code: input.value, platform } });
        if (data.kind !== "client") throw new Error("That code is for a computer agent, not a phone.");
        state.token = data.token;
        localStorage.setItem(TOKEN_KEY, data.token);
        await boot();
      } catch (ex) {
        err.textContent = ex.message;
        btn.disabled = false;
      }
    },
  }, input, btn, err);
  const app = $("#app");
  app.className = "";
  app.replaceChildren(el("div", { class: "pair" }, el("div", { class: "card" },
    el("img", { src: "/static/icons/mark.svg", alt: "" }),
    el("h1", { text: "Tinsel Connect" }),
    el("p", { class: "muted", text: "Enter the pairing code shown on your laptop (run 'tinsel-hub pair' or look at the hub window)." }),
    form)));
  input.focus();
}

// ---------------------------------------------------------------- websocket
let ws = null, wsDelay = 1000, pingTimer = null;
function connectWS() {
  if (!state.token) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws/client`);
  ws.onopen = () => ws.send(JSON.stringify({ type: "auth", token: state.token }));
  ws.onmessage = (e) => {
    let ev;
    try { ev = JSON.parse(e.data); } catch { return; }
    onEvent(ev);
  };
  ws.onclose = (e) => {
    state.online = false;
    renderTopbar();
    clearInterval(pingTimer);
    if (e.code === 4401) { signOut("This device's access was removed."); return; }
    if (!state.token) return;
    setTimeout(connectWS, wsDelay);
    wsDelay = Math.min(wsDelay * 2, 20000);
  };
}

function onEvent(ev) {
  switch (ev.type) {
    case "ready":
      state.online = true;
      wsDelay = 1000;
      renderTopbar();
      pingTimer = setInterval(() => ws?.readyState === 1 && ws.send('{"type":"ping"}'), 25000);
      refreshAfterReconnect();
      break;
    case "message":
      if (ev.conversation_id === state.convId) {
        if (ev.message?.role === "assistant") state.streamText = "";
        const i = state.messages.findIndex((m) => m.id === ev.message.id);
        if (i >= 0) state.messages[i] = ev.message; else state.messages.push(ev.message);
        if (ev.message.role === "assistant" && ev.message.content && !ev.message.tool_calls) speak(ev.message.content);
        renderChatTimeline();
      }
      break;
    case "assistant_chunk":
      if (ev.conversation_id === state.convId && ev.token) {
        state.streamText = (state.streamText || "") + ev.token;
        renderChatTimeline();
      }
      break;
    case "task":
      state.tasks.set(ev.task.id, ev.task);
      if (ev.task.status === "succeeded") {
        if (ev.task.tool === "media_control" && typeof ev.task.result?.playing === "boolean") {
          state.mediaPlaying = ev.task.result.playing;
          renderQuickBar();
        } else if (ev.task.tool === "spotify_play" && !ev.task.params?.queue) {
          state.mediaPlaying = true;
          renderQuickBar();
        } else if (ev.task.tool === "system_toggle" && ev.task.result?.setting === "dark_mode") {
          state.darkMode = !!ev.task.result.enabled;
          renderQuickBar();
        } else if (ev.task.tool === "keep_awake" && typeof ev.task.result?.enabled === "boolean") {
          state.keepAwake = ev.task.result.enabled;
          renderQuickBar();
        }
      }
      if (state.page === "chat" && ev.task.conversation_id === state.convId) renderChatTimeline();
      if (state.page === "tasks") renderPage();
      renderNav();
      break;
    case "approval":
      state.tasks.set(ev.task.id, ev.task);
      toast(`Approval needed: ${ev.task.summary}`);
      if (navigator.vibrate) navigator.vibrate(80);
      renderNav();
      if (state.page === "chat") renderChatTimeline();
      break;
    case "assistant_status":
      if (ev.conversation_id === state.convId) {
        state.status = ev.status;
        if (ev.status === "idle") state.streamText = "";
        renderChatTimeline();
        renderComposer();
      }
      break;
    case "device":
      loadDevices().then(() => { renderTopbar(); if (state.page === "devices") renderPage(); });
      break;
    case "settings":
      state.settings = ev.settings;
      applyTheme(state.settings.assistant_name);
      renderTopbar();
      break;
  }
}

async function refreshAfterReconnect() {
  await Promise.allSettled([loadDevices(), loadTasks()]);
  if (state.convId) await openConversation(state.convId, false);
  renderTopbar();
  renderNav();
}

// ---------------------------------------------------------------- data
async function loadDevices() { state.devices = await api("/api/devices"); }
async function loadTasks() {
  for (const t of await api("/api/tasks?limit=150")) state.tasks.set(t.id, t);
}
async function loadConversations() { state.conversations = await api("/api/conversations"); }

async function openConversation(id, render = true) {
  try {
    const conv = await api(`/api/conversations/${id}`);
    state.convId = id;
    localStorage.setItem(CONV_KEY, id);
    state.messages = conv.messages;
    for (const t of conv.tasks) state.tasks.set(t.id, t);
  } catch (e) {
    if (e.status === 404) { state.convId = null; localStorage.removeItem(CONV_KEY); state.messages = []; }
  }
  if (render && state.page === "chat") renderPage();
}

async function newConversation() {
  const conv = await api("/api/conversations", { method: "POST" });
  state.convId = conv.id;
  localStorage.setItem(CONV_KEY, conv.id);
  state.messages = [];
  await loadConversations();
  renderPage();
}

async function sendText(text) {
  text = text.trim();
  if (!text) return;
  if (!state.convId) await newConversation();
  state.status = "thinking";
  try {
    const msg = await api(`/api/conversations/${state.convId}/messages`, { method: "POST", body: { text } });
    if (!state.messages.some((m) => m.id === msg.id)) state.messages.push(msg);
  } catch (e) {
    state.status = "idle";
    toast(e.message, true);
  }
  renderChatTimeline();
  renderComposer();
  loadConversations().then(() => state.page === "chat" && renderConvPicker());
}

// ---------------------------------------------------------------- voice
function speak(text) {
  if (!state.settings.speak_replies || !("speechSynthesis" in window)) return;
  const u = new SpeechSynthesisUtterance(text.slice(0, 600));
  const voice = speechSynthesis.getVoices().find((v) => v.lang?.startsWith("en"));
  if (voice) u.voice = voice;
  speechSynthesis.cancel();
  speechSynthesis.speak(u);
}

function phoneRecognitionAvailable() {
  return "webkitSpeechRecognition" in window || "SpeechRecognition" in window;
}

async function toggleVoice() {
  const v = state.voice;
  if (v.recorder) { v.recorder.stop(); return; }
  if (v.recognition) { v.recognition.stop(); return; }
  const usePhone = state.settings.voice_engine === "phone" || v.phoneFallback;
  if (usePhone) return startPhoneRecognition();
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    if (phoneRecognitionAvailable()) return startPhoneRecognition();
    toast("Voice needs HTTPS (open the app through your Tailscale address).", true);
    return;
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    toast("Microphone permission was denied.", true);
    return;
  }
  const type = ["audio/mp4", "audio/webm;codecs=opus", "audio/webm"].find((t) => MediaRecorder.isTypeSupported(t)) || "";
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  v.chunks = [];
  rec.ondataavailable = (e) => e.data.size && v.chunks.push(e.data);
  rec.onstop = async () => {
    stream.getTracks().forEach((t) => t.stop());
    v.recorder = null;
    renderComposer();
    const blob = new Blob(v.chunks, { type: rec.mimeType || type || "audio/mp4" });
    if (blob.size < 1000) { toast("That was too short. Tap the mic, speak, then tap again.", true); return; }
    toast("Transcribing…");
    try {
      const out = await api("/api/voice/transcribe", { method: "POST", body: blob, headers: { "Content-Type": blob.type } });
      if (out.text) sendText(out.text); else toast("I didn't catch that.", true);
    } catch (e) {
      const laptopBroken = !e.status || e.status >= 500;  // not installed, crashed or unreachable
      if (laptopBroken && phoneRecognitionAvailable()) {
        v.phoneFallback = true;  // for this session only; a reload tries the laptop again
        toast("The laptop couldn't transcribe that, so I'll use the phone's recognition. Tap the mic again.");
      } else toast(e.message || "Couldn't transcribe that.", true);
    }
  };
  v.recorder = rec;
  rec.start();
  renderComposer();
  setTimeout(() => v.recorder === rec && rec.stop(), 30000);
}

function startPhoneRecognition() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { toast("Speech recognition isn't available in this browser.", true); return; }
  const r = new SR();
  r.lang = navigator.language || "en-GB";
  r.interimResults = false;
  r.maxAlternatives = 1;
  r.onresult = (e) => sendText(e.results[0][0].transcript);
  r.onerror = (e) => toast(`Voice error: ${e.error}`, true);
  r.onend = () => { state.voice.recognition = null; renderComposer(); };
  state.voice.recognition = r;
  r.start();
  renderComposer();
}

// ---------------------------------------------------------------- shell
const PAGES = [["chat", "Chat"], ["tasks", "Tasks"], ["devices", "Devices"], ["memory", "Memory"], ["settings", "Settings"]];

function renderShell() {
  const app = $("#app");
  app.className = "app";
  app.replaceChildren(
    el("header", { class: "topbar", id: "topbar" }),
    el("main", { id: "main" }),
    el("nav", { class: "nav", id: "nav", "aria-label": "Sections" }),
  );
  renderTopbar();
  renderNav();
  renderPage();
}

function renderTopbar() {
  const bar = $("#topbar");
  if (!bar) return;
  const name = state.settings.assistant_name || "Lumen";
  document.title = `${name} · Tinsel Connect`;
  const agents = state.devices.filter((d) => d.kind === "agent");
  const up = agents.filter((d) => d.online).length;
  bar.replaceChildren(
    el("img", { src: "/static/icons/mark.svg", alt: "" }),
    el("div", { class: "brand" }, el("strong", { text: name }), el("span", { text: "Tinsel Connect" })),
    el("div", { class: "spacer" }),
    el("div", { class: "conn", title: state.online ? "Connected to the hub" : "Reconnecting to the hub" },
      el("span", { class: "dot " + (state.online ? "on" : "off") }),
      state.online ? (agents.length ? `${up}/${agents.length} computers online` : "Hub connected") : "Offline"),
  );
}

function renderNav() {
  const nav = $("#nav");
  if (!nav) return;
  const pending = [...state.tasks.values()].filter((t) => t.status === "awaiting_approval").length;
  nav.replaceChildren(...PAGES.map(([id, label]) =>
    el("button", { "aria-current": state.page === id ? "page" : null, onclick: () => go(id) },
      icon(id), el("span", { text: label }),
      id === "tasks" && pending ? el("span", { class: "badge", text: String(pending) }) : null)));
}

function go(page) {
  state.page = page;
  renderNav();
  renderPage();
}

function renderPage() {
  const main = $("#main");
  if (!main) return;
  const fn = { chat: renderChat, tasks: renderTasks, devices: renderDevices, memory: renderMemory, settings: renderSettings }[state.page];
  fn(main);
}

function quickActions() {
  const paused = state.mediaPlaying === false;
  const darkOn = state.darkMode === true;
  const awakeOn = state.keepAwake === true;
  return [
    ["📸 Screen", "Take a screenshot"],
    [paused ? "▶ Play" : "⏸ Pause", paused ? "Resume the music" : "Pause the music", () => {
      state.mediaPlaying = paused;
      renderQuickBar();
    }],
    [darkOn ? "☀️ Light" : "🌙 Dark", darkOn ? "Turn off dark mode" : "Turn on dark mode", () => {
      state.darkMode = !darkOn;
      renderQuickBar();
    }],
    [awakeOn ? "😴 Allow sleep" : "☕ Awake", awakeOn ? "Allow sleep" : "Keep my laptop awake", () => {
      state.keepAwake = !awakeOn;
      renderQuickBar();
    }],
    ["📋 Clip", "Read clipboard"],
    ["🔒 Lock", "Lock my laptop"],
  ];
}

function renderQuickBar() {
  const bar = $("#quick-bar");
  if (!bar) return;
  bar.replaceChildren(...quickActions().map(([label, cmd, after]) => el("button", {
    type: "button", class: "quick-chip", text: label,
    onclick: () => { if (after) after(); sendText(cmd); },
  })));
}

// ---------------------------------------------------------------- chat
function renderChat(main) {
  main.replaceChildren(el("div", { class: "chat" },
    el("div", { class: "chat-header", id: "conv-picker" }),
    el("div", { class: "chat-scroll", id: "chat-scroll" }, el("div", { class: "chat-inner", id: "timeline" })),
    el("div", { class: "quick-bar", id: "quick-bar" }),
    el("form", { class: "composer", id: "composer", onsubmit: (e) => { e.preventDefault(); submitComposer(); } }),
  ));
  renderConvPicker();
  renderQuickBar();
  renderChatTimeline();
  renderComposer(true);
}

function renderConvPicker() {
  const box = $("#conv-picker");
  if (!box) return;
  const sel = el("select", { "aria-label": "Conversation", onchange: (e) => openConversation(e.target.value) },
    ...(state.convId ? [] : [el("option", { text: "New conversation", selected: true })]),
    ...state.conversations.map((c) => el("option", { value: c.id, selected: c.id === state.convId, text: c.title })));
  box.replaceChildren(sel,
    el("button", { class: "btn", type: "button", onclick: newConversation, title: "New conversation" }, "New"));
}

function submitComposer() {
  const ta = $("#composer textarea");
  const text = ta.value;
  ta.value = "";
  ta.style.height = "";
  sendText(text);
}

function renderComposer(fresh = false) {
  const form = $("#composer");
  if (!form) return;
  const busy = ["thinking", "working"].includes(state.status);
  const recording = !!(state.voice.recorder || state.voice.recognition);
  let ta = $("textarea", form);
  if (!ta || fresh) {
    ta = el("textarea", { rows: "1", placeholder: `Ask ${state.settings.assistant_name || "Lumen"}…`, "aria-label": "Message",
      enterkeyhint: "send",
      onkeydown: (e) => { if (e.key === "Enter" && !e.shiftKey && !matchMedia("(pointer: coarse)").matches) { e.preventDefault(); submitComposer(); } },
      oninput: (e) => { e.target.style.height = ""; e.target.style.height = Math.min(e.target.scrollHeight, 140) + "px"; } });
  }
  const mic = el("button", { type: "button", class: "icon-btn" + (recording ? " rec" : ""), "aria-label": recording ? "Stop recording" : "Speak", onclick: toggleVoice }, icon("mic"));
  const action = busy
    ? el("button", { type: "button", class: "icon-btn stop", "aria-label": "Stop", onclick: () => api(`/api/conversations/${state.convId}/stop`, { method: "POST" }) }, icon("stop"))
    : el("button", { type: "submit", class: "icon-btn send", "aria-label": "Send" }, icon("send"));
  form.replaceChildren(mic, ta, action);
}

const SUGGESTIONS = [
  "Open VS Code and open the Tinsel project",
  "Take a screenshot of my laptop",
  "Organise my Downloads folder",
  "What was I working on yesterday?",
  "Search the web for free local AI models",
];

function renderChatTimeline() {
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
    const name = state.settings.assistant_name || "Lumen";
    tl.replaceChildren(el("div", { class: "hello" },
      el("img", { src: "/static/icons/mark.svg", alt: "" }),
      el("h1", { text: `Hi, I'm ${name}.` }),
      el("p", { class: "muted", text: "Tell me what you want done. I'll pick the right device." }),
      el("div", { class: "suggestions" }, ...SUGGESTIONS.map((s) => el("button", { type: "button", onclick: () => sendText(s), text: s })))));
    return;
  }
  const nodes = items.map((it) => it.kind === "msg" ? messageNode(it.m) : taskCard(it.task));
  if (state.streamText) {
    nodes.push(el("div", { class: "msg assistant" }, el("div", { class: "bubble" }, ...linkify(state.streamText))));
  } else if (["thinking", "working"].includes(state.status)) {
    nodes.push(el("div", { class: "msg assistant" }, el("div", { class: "bubble typing", "aria-label": "Working" }, el("i"), el("i"), el("i"))));
  }
  const scroller = $("#chat-scroll");
  const atBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  tl.replaceChildren(...nodes);
  if (atBottom || state.status !== "idle") scroller.scrollTop = scroller.scrollHeight;
}

function messageNode(m) {
  return el("div", { class: `msg ${m.role}` }, el("div", { class: "bubble" }, ...linkify(m.content)));
}

const STATUS_LABEL = {
  awaiting_approval: "Needs approval", queued: "Queued", running: "Running", succeeded: "Done",
  failed: "Failed", cancelled: "Cancelled", timed_out: "Timed out", rejected: "Declined",
};

function taskCard(t, full = false) {
  const live = ["queued", "running"].includes(t.status);
  const r = t.result || {};
  const card = el("div", { class: `task-card ${t.status}` },
    el("div", { class: "row" },
      live ? el("span", { class: "spinner", "aria-hidden": "true" }) : null,
      el("div", { class: "grow" },
        el("div", { class: "title", text: t.summary }),
        el("div", { class: "muted small", text: [t.device_name, timeAgo(t.created_at), t.risk !== "safe" ? "sensitive" : null].filter(Boolean).join(" · ") })),
      el("span", { class: `pill ${t.status}`, text: STATUS_LABEL[t.status] || t.status })));
  if (t.status === "awaiting_approval") {
    card.append(el("div", { class: "btn-row" },
      el("button", { class: "btn primary", type: "button", onclick: () => decide(t.id, "approve") }, "Approve"),
      el("button", { class: "btn danger", type: "button", onclick: () => decide(t.id, "reject") }, "Decline")));
  } else if (live) {
    card.append(el("div", { class: "btn-row" },
      el("button", { class: "btn ghost", type: "button", onclick: () => api(`/api/tasks/${t.id}/cancel`, { method: "POST" }).catch((e) => toast(e.message, true)) }, "Cancel")));
  }
  if (t.error && t.status !== "succeeded") card.append(el("div", { class: "muted small", text: t.error }));
  for (const f of r.shared_files || []) {
    if (f.mime?.startsWith("image/")) card.append(el("a", { href: f.url, target: "_blank" }, el("img", { class: "shot", src: f.url, alt: f.name })));
    else card.append(el("div", { class: "files" }, el("a", { href: f.url + "&download=1", text: `Download ${f.name}` })));
  }
  if (r.output_tail && (full || t.status !== "succeeded")) card.append(el("pre", { class: "out", text: r.output_tail }));
  return card;
}

async function decide(id, verb) {
  try {
    const t = await api(`/api/tasks/${id}/${verb}`, { method: "POST" });
    state.tasks.set(t.id, t);
    renderNav();
    renderPage();
  } catch (e) { toast(e.message, true); }
}

// ---------------------------------------------------------------- tasks / files / schedules / activity
async function renderTasks(main) {
  const tabs = el("div", { class: "chips" }, ...[["tasks", "Tasks"], ["schedules", "Schedules"], ["files", "Files"], ["activity", "Activity log"]].map(([id, label]) =>
    el("button", { "aria-pressed": String(state.taskTab === id), onclick: () => { state.taskTab = id; renderPage(); } }, label)));
  const body = el("div", { class: "narrow" });
  main.replaceChildren(el("div", { class: "page" }, el("div", { class: "narrow" }, el("h2", { text: "Tasks and activity" }), tabs), body));
  if (state.taskTab === "tasks") {
    const all = [...state.tasks.values()].sort((a, b) => b.created_at - a.created_at);
    const pending = all.filter((t) => t.status === "awaiting_approval");
    if (pending.length) body.append(el("h3", { text: "Waiting for you" }), ...pending.map((t) => taskCard(t)));
    body.append(el("h3", { text: "History" }));
    const rest = all.filter((t) => t.status !== "awaiting_approval");
    body.append(...(rest.length ? rest.map((t) => taskCard(t, true)) : [el("div", { class: "empty", text: "No tasks yet." })]));
  } else if (state.taskTab === "schedules") {
    const promptIn = el("input", { type: "text", placeholder: "Reminder or command (e.g. Stretch legs)" });
    const minsIn = el("input", { type: "number", min: "1", placeholder: "In minutes (e.g. 15)" });
    const dailyIn = el("input", { type: "text", placeholder: "Or daily HH:MM (e.g. 08:30)" });
    const kindSel = el("select", {},
      el("option", { value: "reminder", text: "Reminder" }),
      el("option", { value: "command", text: "Run command" }));
    body.append(el("form", { class: "card", onsubmit: async (e) => {
      e.preventDefault();
      const payload = { prompt: promptIn.value.trim(), kind: kindSel.value };
      if (dailyIn.value.trim()) payload.daily_time = dailyIn.value.trim();
      else if (minsIn.value) payload.delay_minutes = Number(minsIn.value);
      try {
        await api("/api/schedules", { method: "POST", body: payload });
        toast("Schedule created.");
        renderPage();
      } catch (ex) { toast(ex.message, true); }
    } },
      el("div", { class: "title", text: "New schedule" }),
      promptIn,
      el("div", { class: "btn-row" }, minsIn, dailyIn),
      el("div", { class: "btn-row" }, kindSel, el("button", { class: "btn primary", type: "submit" }, "Add"))));
    const items = await api("/api/schedules");
    body.append(...(items.length ? items.map((s) => el("div", { class: "card row" },
      el("div", { class: "grow" },
        el("div", { class: "title", text: s.prompt }),
        el("div", { class: "muted small", text: `${s.kind} · next ${s.run_at_iso}${s.daily_time ? ` (daily ${s.daily_time})` : ""}` })),
      el("button", { class: "btn ghost", onclick: async () => { await api(`/api/schedules/${s.id}`, { method: "DELETE" }); renderPage(); } }, "Delete")))
      : [el("div", { class: "empty", text: "No active reminders or schedules." })]));
  } else if (state.taskTab === "files") {
    const folderSel = el("select", {}, ...["Downloads", "Desktop", "Documents", "Pictures"].map((f) => el("option", { value: f, text: f })));
    const fileInput = el("input", { type: "file" });
    body.append(el("div", { class: "card" },
      el("div", { class: "title", text: "Send a file to your laptop" }),
      el("div", { class: "btn-row" }, fileInput, folderSel,
        el("button", { class: "btn primary", type: "button", onclick: async () => {
          const f = fileInput.files?.[0];
          if (!f) { toast("Choose a file first.", true); return; }
          try {
            const resp = await fetch(`/api/files/upload?filename=${encodeURIComponent(f.name)}&folder=${encodeURIComponent(folderSel.value)}`, {
              method: "POST",
              headers: { Authorization: `Bearer ${state.token}`, "Content-Type": f.type || "application/octet-stream" },
              body: f,
            });
            const out = await resp.json();
            if (!resp.ok) throw new Error(out.detail || resp.statusText);
            toast(out.device_saved ? `Saved ${f.name} to ${folderSel.value}.` : (out.device_error || "Uploaded to hub."));
            renderPage();
          } catch (ex) { toast(ex.message, true); }
        } }, "Upload"))));
    const files = await api("/api/files");
    body.append(...(files.length ? files.map((f) => el("div", { class: "card row" },
      el("div", { class: "grow" }, el("div", { class: "title ellipsis", text: f.name }), el("div", { class: "muted small", text: `${Math.ceil(f.size / 1024)} KB · ${timeAgo(f.created_at)}` })),
      el("a", { class: "btn", href: f.url + "&download=1", text: "Open" }),
      el("button", { class: "btn ghost", onclick: async () => { await api(`/api/files/${f.id}`, { method: "DELETE" }); renderPage(); } }, "Delete")))
      : [el("div", { class: "empty", text: "Screenshots and files sent from your devices appear here." })]));
  } else {
    const rows = await api("/api/audit?limit=150");
    body.append(...rows.map((r) => el("div", { class: "card" },
      el("div", { class: "row" }, el("div", { class: "grow title", text: r.event.replaceAll("_", " ") }), el("span", { class: "muted small", text: new Date(r.ts * 1000).toLocaleString() })),
      el("div", { class: "muted small", text: `by ${deviceName(r.actor)}` }))));
  }
}

function deviceName(id) {
  return state.devices.find((d) => d.id === id)?.name || id;
}

// ---------------------------------------------------------------- devices
async function renderDevices(main) {
  await loadDevices().catch(() => {});
  const page = el("div", { class: "page" });
  const box = el("div", { class: "narrow" });
  page.append(box);
  main.replaceChildren(page);
  box.append(el("h2", { text: "Devices" }));
  for (const d of state.devices) {
    const online = d.kind === "agent" ? d.online : d.this_device;
    box.append(el("div", { class: "card" },
      el("div", { class: "row" },
        el("span", { class: "dot " + (online ? "on" : d.kind === "agent" ? "off" : "") }),
        el("div", { class: "grow" },
          el("div", { class: "title", text: d.name + (d.this_device ? " (this device)" : "") }),
          el("div", { class: "muted small", text: [d.kind === "agent" ? "Computer" : "Phone / browser", d.platform || d.info?.platform, d.kind === "agent" ? (online ? "online" : "last seen " + timeAgo(d.last_seen)) : "seen " + timeAgo(d.last_seen)].filter(Boolean).join(" · ") }))),
      d.kind === "agent" && d.info?.projects?.length ? el("div", { class: "muted small", text: "Projects: " + d.info.projects.join(", ") }) : null,
      el("div", { class: "btn-row" },
        el("button", { class: "btn", onclick: async () => {
          const name = prompt("New name", d.name);
          if (name) { await api(`/api/devices/${d.id}`, { method: "PATCH", body: { name } }); renderPage(); }
        } }, "Rename"),
        el("button", { class: "btn danger", onclick: async () => {
          if (!confirm(`Remove ${d.name}? It will need to be paired again.`)) return;
          await api(`/api/devices/${d.id}`, { method: "DELETE" });
          if (d.this_device) signOut(); else renderPage();
        } }, "Remove"))));
  }
  const codeBox = el("div");
  box.append(el("h3", { text: "Add a device" }), el("div", { class: "card" },
    el("p", { class: "muted", text: "Create a one-time code (valid 10 minutes), then enter it on the new device." }),
    el("div", { class: "btn-row" },
      el("button", { class: "btn primary", onclick: () => makeCode("client", codeBox) }, "Phone or browser"),
      el("button", { class: "btn", onclick: () => makeCode("agent", codeBox) }, "Computer agent")),
    codeBox));
  try {
    const st = await api("/api/status");
    const m = st.model?.primary || st.model;
    box.append(el("h3", { text: "Hub" }), el("div", { class: "card" },
      el("div", { text: `AI model: ${m?.ok ? `${m.model}${m.installed === false ? " (not downloaded yet)" : ""}` : "not running, using built-in commands"}` }),
      el("div", { class: "muted small", text: `Speech-to-text on laptop: ${st.voice_installed ? "installed" : "not installed (phone recognition used)"}` }),
      st.resources?.hub_rss_mb ? el("div", { class: "muted small", text: `Hub memory ${st.resources.hub_rss_mb} MB · laptop CPU ${st.resources.system_cpu_percent}% · RAM ${st.resources.system_ram_percent}%` }) : null));
  } catch { /* status is optional */ }
}

async function makeCode(kind, box) {
  const name = kind === "agent" ? prompt("Computer name", "ETA-01") : prompt("Device name", "Phone");
  if (name === null) return;
  const out = await api("/api/pairing-codes", { method: "POST", body: { kind, name } });
  box.replaceChildren(el("div", { class: "code-box", text: out.code }),
    el("div", { class: "muted small", text: kind === "agent" ? `On the computer run: tinsel-agent pair --code ${out.code}` : "Open this app on the new device and enter the code." }));
}

// ---------------------------------------------------------------- memory
async function renderMemory(main) {
  const cats = [["all", "All"], ["preference", "Preferences"], ["personal", "Personal"], ["project", "Projects"], ["knowledge", "Knowledge"], ["docs", "Saved pages"]];
  const box = el("div", { class: "narrow" });
  main.replaceChildren(el("div", { class: "page" }, box));
  box.append(el("h2", { text: "Memory" }),
    el("p", { class: "muted", text: "Everything the assistant remembers. Edit or delete anything." }),
    el("div", { class: "chips" }, ...cats.map(([id, label]) => el("button", { "aria-pressed": String(state.memFilter === id), onclick: () => { state.memFilter = id; renderPage(); } }, label))));
  if (state.memFilter === "docs") {
    const docs = await api("/api/documents");
    box.append(...(docs.length ? docs.map((d) => el("div", { class: "card row" },
      el("div", { class: "grow" }, el("div", { class: "title ellipsis", text: d.title }), el("div", { class: "muted small ellipsis", text: d.source })),
      el("button", { class: "btn ghost", onclick: async () => { await api(`/api/documents/${d.id}`, { method: "DELETE" }); renderPage(); } }, "Delete")))
      : [el("div", { class: "empty", text: "Pages you ask me to save appear here." })]));
    return;
  }
  const content = el("textarea", { rows: "2", placeholder: "Something to remember, e.g. 'My main project is Tinsel'" });
  const cat = el("select", {}, ...cats.slice(1, 5).map(([id, label]) => el("option", { value: id, text: label, selected: id === (state.memFilter === "all" ? "personal" : state.memFilter) })));
  box.append(el("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    try { await api("/api/memories", { method: "POST", body: { content: content.value, category: cat.value } }); renderPage(); }
    catch (ex) { toast(ex.message, true); }
  } }, content, el("div", { class: "btn-row" }, cat, el("button", { class: "btn primary", type: "submit" }, "Remember"))));
  const q = state.memFilter === "all" ? "" : `?category=${state.memFilter}`;
  const mems = await api(`/api/memories${q}`);
  box.append(...(mems.length ? mems.map(memoryCard) : [el("div", { class: "empty", text: "Nothing saved yet." })]));
}

function memoryCard(m) {
  const text = el("div", { text: m.content });
  const card = el("div", { class: "card" }, text,
    el("div", { class: "muted small", text: `${m.category}${m.project ? " · " + m.project : ""} · ${m.source === "assistant" ? "saved by assistant" : "added by you"} · ${timeAgo(m.updated_at)}` }));
  card.append(el("div", { class: "btn-row" },
    el("button", { class: "btn", onclick: () => {
      const ta = el("textarea", { rows: "3" });
      ta.value = m.content;
      text.replaceWith(ta);
      card.querySelector(".btn-row").replaceChildren(
        el("button", { class: "btn primary", onclick: async () => {
          try { await api(`/api/memories/${m.id}`, { method: "PATCH", body: { content: ta.value } }); renderPage(); } catch (e) { toast(e.message, true); }
        } }, "Save"),
        el("button", { class: "btn ghost", onclick: renderPage }, "Cancel"));
    } }, "Edit"),
    el("button", { class: "btn danger", onclick: async () => { await api(`/api/memories/${m.id}`, { method: "DELETE" }); renderPage(); } }, "Delete")));
  return card;
}

// ---------------------------------------------------------------- settings
function b64UrlToUint8(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

function pushCard() {
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const enable = async () => {
    try {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") { toast("Notification permission was not granted.", true); return; }
      const { public_key } = await api("/api/push/vapid-key");
      const reg = await navigator.serviceWorker.ready;
      const sub = (await reg.pushManager.getSubscription()) || await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: b64UrlToUint8(public_key),
      });
      const j = sub.toJSON();
      await api("/api/push/subscribe", { method: "POST", body: { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth } });
      toast("Push notifications enabled.");
    } catch (ex) { toast(ex.message, true); }
  };
  const test = async () => {
    try {
      const r = await api("/api/push/test", { method: "POST" });
      if (r.sent) toast("Test notification sent.");
      else if (r.subscriptions) toast("Device is subscribed, but delivery failed (check hub.log).", true);
      else toast("No subscribed devices yet.");
    } catch (ex) { toast(ex.message, true); }
  };
  return el("div", { class: "card" },
    el("p", { class: "muted small", text: supported
      ? "Get alerts on your phone for reminders and approval requests even when the app is closed. On iPhone, add this app to your Home Screen first (iOS 16.4+)."
      : "Push notifications aren't supported in this browser tab. On iPhone, tap Share → Add to Home Screen, then open the app from there." }),
    supported ? el("div", { class: "btn-row" },
      el("button", { class: "btn primary", type: "button", onclick: enable }, "Enable notifications"),
      el("button", { class: "btn ghost", type: "button", onclick: test }, "Send test")) : null);
}

function spotifyCard(s) {
  const sp = s.spotify || {};
  const redirect = `${location.origin}/api/spotify/callback`;
  const idInput = el("input", { type: "text", maxlength: "32", placeholder: "Client ID (32 characters)", autocomplete: "off", spellcheck: "false" });
  idInput.value = s.spotify_client_id || "";
  const connect = async () => {
    const id = idInput.value.trim().toLowerCase();
    if (!/^[0-9a-f]{32}$/.test(id)) { toast("Paste the 32-character Client ID from your Spotify app.", true); return; }
    try {
      state.settings = await api("/api/settings", { method: "PUT", body: { spotify_client_id: id } });
      const out = await api("/api/spotify/login", { method: "POST", body: { origin: location.origin } });
      location.href = out.url;
    } catch (ex) { toast(ex.message, true); }
  };
  const disconnect = async () => {
    try {
      await api("/api/spotify/disconnect", { method: "POST" });
      state.settings = await api("/api/settings");
      renderPage();
    } catch (ex) { toast(ex.message, true); }
  };
  return el("div", { class: "card" },
    el("p", { class: "muted small", text: sp.connected
      ? "Connected. Ask things like \"play Essence by Wizkid\" or \"play some Burna Boy\". Needs Premium."
      : "Needs Spotify Premium. One-time setup: at developer.spotify.com, open the Dashboard, create an app (tick Web API), add the redirect URI below, then copy its Client ID here and tap Connect." }),
    el("label", { class: "field" }, el("span", { text: "Redirect URI to add in your Spotify app" }),
      el("code", { class: "small", text: redirect })),
    el("label", { class: "field" }, el("span", { text: "Client ID" }), idInput),
    el("div", { class: "btn-row" },
      el("button", { class: "btn primary", type: "button", onclick: connect }, sp.connected ? "Reconnect Spotify" : "Connect Spotify"),
      sp.connected ? el("button", { class: "btn ghost", type: "button", onclick: disconnect }, "Disconnect") : null));
}

function renderSettings(main) {
  const s = state.settings;
  const name = el("input", { type: "text", maxlength: "30" }); name.value = s.assistant_name || "Lumen";
  const user = el("input", { type: "text", maxlength: "60", placeholder: "What should I call you?" }); user.value = s.user_name || "";
  const persona = el("textarea", { rows: "3", maxlength: "1000", placeholder: "Personality and tone (optional)" }); persona.value = s.persona || "";
  const speakBox = el("input", { type: "checkbox", checked: !!s.speak_replies });
  const engine = el("select", {},
    el("option", { value: "laptop", text: "Laptop (Whisper, private, offline)", selected: s.voice_engine !== "phone" }),
    el("option", { value: "phone", text: "Phone's built-in recognition", selected: s.voice_engine === "phone" }));
  const trusted = new Set(s.trusted_tools || []);
  const trustBoxes = (s.trustable_tools || []).map((t) => {
    const cb = el("input", { type: "checkbox", checked: trusted.has(t.name), value: t.name });
    return el("label", { class: "switch" }, cb, el("span", {}, el("strong", { text: t.name.replaceAll("_", " ") }), el("span", { class: "muted small", text: " " + t.description })));
  });
  const form = el("form", { onsubmit: async (e) => {
    e.preventDefault();
    try {
      state.settings = await api("/api/settings", { method: "PUT", body: {
        assistant_name: name.value.trim() || "Lumen", user_name: user.value.trim(), persona: persona.value.trim(),
        speak_replies: speakBox.checked, voice_engine: engine.value,
        trusted_tools: trustBoxes.map((l) => $("input", l)).filter((c) => c.checked).map((c) => c.value) } });
      toast("Saved.");
      applyTheme(state.settings.assistant_name);
      renderTopbar();
    } catch (ex) { toast(ex.message, true); }
  } },
  el("div", { class: "card" },
    el("label", { class: "field" }, el("span", { text: "Assistant's name" }), name),
    el("label", { class: "field" }, el("span", { text: "Your name" }), user),
    el("label", { class: "field" }, el("span", { text: "Personality" }), persona)),
  el("h3", { text: "Voice" }),
  el("div", { class: "card" },
    el("label", { class: "field" }, el("span", { text: "Speech recognition" }), engine),
    el("label", { class: "switch" }, speakBox, el("span", { text: "Read replies aloud" }))),
  el("h3", { text: "Spotify" }),
  spotifyCard(s),
  el("h3", { text: "Push notifications" }),
  pushCard(),
  el("h3", { text: "Trusted actions" }),
  el("div", { class: "card" },
    el("p", { class: "muted small", text: "These normally ask first. Tick one to let it run without asking. Deleting and overwriting files always ask." }),
    ...trustBoxes),
  el("div", { class: "btn-row" }, el("button", { class: "btn primary", type: "submit" }, "Save settings")));
  main.replaceChildren(el("div", { class: "page" }, el("div", { class: "narrow" },
    el("h2", { text: "Settings" }), form,
    el("h3", { text: "Backup & Data" }),
    el("div", { class: "card" },
      el("p", { class: "muted small", text: "Download a full backup of your conversations, memories, schedules and settings." }),
      el("div", { class: "btn-row" },
        el("button", { class: "btn", type: "button", onclick: async () => {
          try {
            const resp = await fetch("/api/backup", { headers: { Authorization: `Bearer ${state.token}` } });
            if (!resp.ok) throw new Error("Backup failed");
            const blob = await resp.blob();
            const a = document.createElement("a");
            a.href = URL.createObjectURL(blob);
            a.download = "tinsel-connect-backup.db";
            a.click();
            toast("Backup downloaded.");
          } catch (ex) { toast(ex.message, true); }
        } }, "Download backup"),
        el("button", { class: "btn ghost", type: "button", onclick: async () => {
          try {
            const r = await api("/api/memories/reindex", { method: "POST" });
            toast(r.available ? `Indexed ${r.indexed} memories for semantic search.` : "Pull 'nomic-embed-text' in Ollama to enable semantic search.");
          } catch (ex) { toast(ex.message, true); }
        } }, "Index memories"))),
    el("h3", { text: "This device" }),
    el("div", { class: "card" },
      el("p", { class: "muted small", text: `Paired as ${state.me?.device?.name || "this device"}.` }),
      el("button", { class: "btn danger", onclick: () => confirm("Forget this device's pairing?") && signOut() }, "Sign out of this device")))));
}

// ---------------------------------------------------------------- boot
async function boot() {
  if (!state.token) { renderPairing(); return; }
  try {
    state.me = await api("/api/me");
  } catch (e) {
    if (e.message !== "unauthorised") {
      $("#app").replaceChildren(el("div", { class: "pair" }, el("div", { class: "card" },
        el("h1", { text: "Can't reach the hub" }),
        el("p", { class: "muted", text: "Check that the laptop is on, the hub is running and Tailscale is connected on this phone." }),
        el("button", { class: "btn primary", onclick: boot }, "Try again"))));
    }
    return;
  }
  state.settings = state.me.settings;
  applyTheme(state.settings.assistant_name);
  await Promise.allSettled([loadConversations(), loadDevices(), loadTasks()]);
  if (state.convId) await openConversation(state.convId, false);
  if (!state.convId && state.conversations[0]) await openConversation(state.conversations[0].id, false);
  renderShell();
  connectWS();
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.token && (!ws || ws.readyState > 1)) connectWS();
});
boot();
