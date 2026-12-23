// The window: draws the runner's state and sends what the person clicks. All text from the runner is set as text,
// never as HTML.
"use strict";

const tauri = window.__TAURI__;
let state = { phase: "starting" };
let app = { version: "", autostart: false, updating: null };
let pairing = { busy: false, error: null };
let notice = null;
let confirmUnpair = false;
let nextId = 1;
const waiting = new Map();

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "onclick" || key === "onsubmit" || key === "onchange") node[key] = value;
    else if (key === "checked" || key === "disabled") node[key] = true;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}
const button = (text, onclick, props = {}) => el("button", { type: "button", onclick, ...props }, text);

// → null, or what went wrong
async function ask(cmd, fields = {}) {
  const id = nextId++;
  const answer = new Promise((resolve) => waiting.set(id, resolve));
  try {
    await tauri.core.invoke("engine", { msg: { id, cmd, ...fields } });
  } catch (e) {
    waiting.delete(id);
    return String(e);
  }
  if (cmd === "watch" || cmd === "quit") { waiting.delete(id); return null; }   // sent by the shell, without this id
  return answer;
}
async function act(cmd, fields) {
  notice = await ask(cmd, fields);
  draw();
}
const open = (place, id) => tauri.core.invoke("open_page", { place, id: id ?? null }).catch(() => {});

const PHASES = {
  starting: ["off", "Starting…", "Opening the runner's Chrome."],
  ready: ["ready", "Ready", "Waiting for work. You can close this window."],
  working: ["working", "Working", ""],
  paused: ["off", "Paused", "No jobs run until you resume."],
  offline: ["off", "No connection", "Can't reach scraper0. It keeps trying by itself."],
  signing_in: ["working", "Waiting for you to sign in", ""],
  update_required: ["attention", "Updating", "This version is too old for scraper0. A new one installs by itself in a few minutes."],
  error: ["attention", "Something went wrong", "It keeps trying by itself."],
};

function ago(iso) {
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const at = new Date(iso);
  const time = at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return at.toDateString() === new Date().toDateString() ? time
    : `${at.toLocaleDateString([], { day: "numeric", month: "short" })}, ${time}`;
}

function pairView() {
  const form = el("form", {
    class: "stack",
    onsubmit: async (e) => {
      e.preventDefault();
      const code = document.getElementById("code").value;
      pairing = { busy: true, error: null, code };
      draw();
      const error = await ask("pair", { code });
      pairing = { busy: false, error, code: error ? code : "" };
      draw();
    },
  },
  el("label", { for: "code" }, "Pairing code"),
  el("input", { type: "text", id: "code", autocomplete: "off", spellcheck: "false", value: pairing.code || "",
                "aria-describedby": pairing.error ? "code-error" : null }),
  pairing.error && el("p", { class: "error", id: "code-error", role: "alert" }, pairing.error),
  el("div", {}, el("button", { type: "submit", class: "primary", disabled: pairing.busy }, pairing.busy ? "Connecting…" : "Connect")));
  return [
    el("h1", {}, "Connect this computer"),
    el("div", { class: "card stack" },
      el("ol", {},
        el("li", {}, button("Open Local runners in scraper0", () => open("runners"), { class: "link" }), " and sign in."),
        el("li", {}, "Create a pairing code there."),
        el("li", {}, "Paste it here.")),
      form),
  ];
}

function chromeView() {
  return [el("h1", {}, "Google Chrome is needed"),
    el("div", { class: "card stack" },
      el("p", {}, "The runner works in Google Chrome, which isn't installed on this computer. Install it and this window continues by itself."),
      el("div", {}, button("Get Google Chrome", () => open("chrome"), { class: "primary" })))];
}

function revokedView() {
  return [el("h1", {}, "This computer was disconnected"),
    el("div", { class: "card stack" },
      el("p", {}, "Someone removed this runner in scraper0, so it no longer gets jobs. Connect it again with a new pairing code."),
      el("div", {}, button("Connect again", () => act("unpair"), { class: "primary" })))];
}

function signInCard() {
  if (state.phase === "signing_in") {
    return el("div", { class: "card warn stack" },
      el("p", {}, "A Chrome window is open. Sign in to LinkedIn there, then come back and press the button."),
      el("div", {}, button("I've signed in", () => act("sign_in_done"), { class: "primary" })));
  }
  const site = state.attention && state.sites[state.attention.site];
  const never = !site && state.sites?.["linkedin-com"] && !state.sites["linkedin-com"].sign_in;
  if (!site && !never && !state.sign_in_error) return null;
  const name = site ? site.name : "LinkedIn";
  return el("div", { class: "card warn stack" },
    el("p", {}, state.sign_in_error || (never ? `One last step: sign in to ${name} in the runner's own Chrome. Your password stays on this computer.`
      : `${name} signed you out. Jobs on it wait until you sign in again.`)),
    el("div", {}, button(`Sign in to ${name}`, () => act("sign_in", { site: state.attention?.site || "linkedin-com" }), { class: "primary" })));
}

function statusCard() {
  const [dot, title, text] = PHASES[state.phase] || PHASES.starting;
  const job = state.phase === "working" ? state.job : null;
  const canWatch = state.phase === "working" || state.phase === "ready";
  return el("div", { class: "card stack" },
    el("div", { class: "status" }, el("span", { class: `dot ${dot}`, "aria-hidden": "true" }), el("h1", {}, title)),
    job ? el("div", { class: "wrap" }, el("p", {}, job.title), job.note && el("p", { class: "soft small" }, job.note))
      : (state.detail || text) && el("p", { class: "soft wrap" }, state.detail || text),
    state.paused && job && el("p", { class: "soft small" }, "Pauses when this job is done."),
    el("div", { class: "row" },
      canWatch && (state.window === "shown" ? button("Hide browser", () => act("hide"))
        : button("Watch live", () => act("watch"))),
      state.phase !== "signing_in" && (state.paused ? button("Resume", () => act("resume"), { class: "primary" })
        : button("Pause", () => act("pause")))),
    notice && el("p", { class: "error", role: "alert" }, notice));
}

function todayCard() {
  const sites = Object.values(state.sites || {});
  if (!sites.length) return null;
  return el("div", { class: "card" }, el("h2", {}, "Today"),
    ...sites.map((s) => el("div", { class: "row spread" },
      el("span", {}, `${s.name}: `, el("span", { class: "soft" },
        s.sign_in === "ok" ? "signed in" : s.sign_in ? "signed out" : "not signed in yet")),
      el("span", { class: "soft" }, s.pages_cap ? `${s.pages_today} of ${s.pages_cap} pages opened` : `${s.pages_today} pages opened`))));
}

function recentCard() {
  const rows = (state.recent || []).slice(0, 20);
  return el("div", { class: "card" }, el("h2", {}, "Recent jobs"),
    rows.length ? el("ul", {}, ...rows.map((r) => el("li", { class: "job wrap" },
      button(r.title, () => open("job", r.id), { class: "link", title: "See the result in scraper0" }),
      el("p", { class: "small soft" }, `${ago(r.finished_at)}${r.items !== null && r.items !== undefined ? ` · ${r.items} found` : ""}`),
      !r.ok && el("p", { class: "small error" }, r.error || "It did not finish.")))) 
      : el("p", { class: "soft" }, "Nothing yet. Jobs show up here as they run."));
}

function settingsCard() {
  const r = state.runner;
  return el("div", { class: "card stack" }, el("h2", {}, "This computer"),
    r && el("p", { class: "wrap" }, `${r.name || "Runner"}, connected to ${r.workspace || "scraper0"} as ${r.account || "you"}`),
    el("label", { class: "check" }, el("input", {
      type: "checkbox", checked: app.autostart,
      onchange: async (e) => {
        try { app.autostart = await tauri.core.invoke("set_autostart", { on: e.target.checked }); } catch (err) { notice = String(err); }
        draw();
      },
    }), "Start when I turn on this computer"),
    confirmUnpair
      ? el("div", { class: "stack" }, el("p", {}, "Disconnect this computer? It stops getting jobs until you pair it again."),
          el("div", { class: "row" }, button("Disconnect", () => { confirmUnpair = false; act("unpair"); }, { class: "primary" }),
            button("Keep it connected", () => { confirmUnpair = false; draw(); })))
      : el("div", { class: "row spread" },
          r ? button("Disconnect this computer", () => { confirmUnpair = true; draw(); }, { class: "link" }) : el("span"),
          el("span", { class: "soft small" }, `Version ${app.version}`)));
}

function views() {
  if (app.updating) return [el("h1", {}, "Updating"), el("div", { class: "card" }, el("p", {}, `Installing version ${app.updating}. The runner is back in a moment.`))];
  if (state.phase === "unpaired") return pairView();
  if (state.phase === "chrome_missing") return chromeView();
  if (state.phase === "revoked") return revokedView();
  return [signInCard(), statusCard(), todayCard(), recentCard(), settingsCard()];
}

function draw() {
  const root = document.getElementById("app");
  const typed = document.getElementById("code");
  if (typed && !pairing.busy) pairing.code = typed.value;
  const focused = document.activeElement?.id;
  root.replaceChildren(...views().filter(Boolean));
  if (focused) document.getElementById(focused)?.focus();
}

async function start() {
  await tauri.event.listen("engine", ({ payload }) => {
    if (payload.type === "state") { state = payload; draw(); }
    else if (payload.type === "reply" && waiting.has(payload.id)) {
      waiting.get(payload.id)(payload.ok ? null : payload.error || "It did not work.");
      waiting.delete(payload.id);
    }
  });
  await tauri.event.listen("updating", ({ payload }) => { app.updating = payload; draw(); });
  const now = await tauri.core.invoke("current");
  app = { version: now.version, autostart: now.autostart, updating: now.updating };
  state = now.state;
  draw();
  setInterval(draw, 60000);        // "3 min ago" moves on
}
start();
