// App shell: nav rail, top bar (connection + safety posture + Stop), theme,
// router. Views are ES modules under ./views/ exporting `render(root, ctx)`.
// This file owns the only global state (the status snapshot) and re-renders the
// chrome around the view.

import { h, mount, on } from "./dom.js";
import { api, ingestTokenFromFragment, setToken } from "./api.js";
import { navigate, onRoute, parseHash } from "./router.js";
import { toast, banner, icon, loadingRows, card, emptyState, errorState, field, closeOverlays,
         clearStickyToasts, mountAnnouncer } from "./components.js";
import { timeOf } from "./format.js";
import { cancelScan, noteVehicle, scans, wireScans } from "./scans.js";
import { busLabel } from "./vehicle.js";

// Icons are names into components.js's SVG set: 16px, 1.5px stroke, currentColor.
const NAV = [
  ["Read", [
    { path: "/", label: "Dashboard", glyph: "table" },
    { path: "/live", label: "Live data", glyph: "activity" },
    { path: "/modules", label: "Modules & codes", glyph: "layers" },
    { path: "/repairs", label: "Repairs", glyph: "check-circle" },
    { path: "/dids", label: "Identifiers (DIDs)", glyph: "tag" },
  ]],
  ["Guarded", [
    { path: "/security", label: "Security 0x27", glyph: "lock", guarded: true },
    { path: "/writes", label: "Writes", glyph: "pencil", writes: true, guarded: true },
  ]],
  ["AI", [
    { path: "/assistant", label: "Assistant", glyph: "sparkles" },
  ]],
  ["Data", [
    { path: "/battery", label: "Hybrid battery", glyph: "gauge" },
    { path: "/capture", label: "Capture", glyph: "download" },
    { path: "/db", label: "Database", glyph: "database" },
    { path: "/reports", label: "Reports", glyph: "file" },
  ]],
  ["System", [
    { path: "/raw", label: "Raw console", glyph: "terminal" },
    { path: "/settings", label: "Settings", glyph: "sliders" },
    { path: "/help", label: "Help", glyph: "help" },
  ]],
];

const VIEWS = {
  "/": () => import("./views/dashboard.js"),
  "/live": () => import("./views/live.js"),
  "/modules": () => import("./views/modules.js"),
  "/dids": () => import("./views/dids.js"),
  "/security": () => import("./views/security.js"),
  "/writes": () => import("./views/writes.js"),
  "/assistant": () => import("./views/assistant.js"),
  "/battery": () => import("./views/battery.js"),
  "/capture": () => import("./views/capture.js"),
  "/db": () => import("./views/db.js"),
  "/reports": () => import("./views/reports.js"),
  "/repairs": () => import("./views/repairs.js"),
  "/raw": () => import("./views/raw.js"),
  "/settings": () => import("./views/settings.js"),
  "/help": () => import("./views/help.js"),
};

// Screens that are read like prose, not like a data grid.
const PROSE = new Set(["/help", "/assistant", "/settings"]);

// `#/dashboard` is accepted as an alias for the dashboard, so a hand-typed or
// bookmarked URL never lands on "Not found" while the rail still highlights the
// canonical route.
const ALIASES = { "/dashboard": "/" };

const state = {
  view: null,          // active view module ({dispose?})
  navigation: 0,       // the current visit; anything older must not touch the page
  status: null,        // {health, status}, or null while nothing is known
  online: true,
  lastSeen: null,
  needsToken: false,
  settings: { theme: localStorage.getItem("pacifica-obd.theme") || "system" },
};

/* ------------------------------------------------------------------- theme */

function applyTheme() {
  const choice = state.settings.theme;
  const system = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  const resolved = choice === "system" ? system : choice;
  document.documentElement.dataset.theme = resolved;
  document.dispatchEvent(new CustomEvent("themechange", { detail: { theme: resolved } }));
  const group = document.getElementById("theme-toggle");
  if (group) {
    for (const button of group.querySelectorAll("[data-theme-choice]")) {
      button.setAttribute("aria-pressed", button.dataset.themeChoice === choice ? "true" : "false");
    }
    group.title = `Theme: ${choice === "system" ? `system (${resolved})` : choice}`;
  }
}

function setTheme(choice, persist = true) {
  state.settings.theme = choice;
  if (persist) localStorage.setItem("pacifica-obd.theme", choice);
  applyTheme();
}

const THEMES = ["system", "light", "dark"];

/* ---------------------------------------------------------------- nav rail */

let navWrites = null;

// The links are rebuilt only when the set of screens changes: the status poll runs
// every few seconds and must not take the keyboard focus away from a link.
function renderNav(activePath) {
  const groups = document.getElementById("rail-groups");
  const writes = state.status ? !state.status.health.read_only : false;
  if (writes !== navWrites) {
    navWrites = writes;
    mount(groups, NAV.map(([title, items]) => {
      const links = items.filter((item) => !item.writes || writes)
        .map((item) => h("a.rail__link", {
          href: `#${item.path}`, title: item.label, dataset: { path: item.path },
        },
          h("span.glyph", { "aria-hidden": "true" }, icon(item.glyph)),
          h("span.rail__label", { text: item.label }),
          item.guarded ? h("span.lockchip", null, icon("lock", { size: 12 })) : null));
      return links.length ? h("nav.rail__group", { "aria-label": title },
        h("div.eyebrow", { text: title }), links) : null;
    }));
  }
  for (const link of groups.querySelectorAll(".rail__link")) {
    if (link.dataset.path === activePath) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

/* --------------------------------------------- the rail as a mobile sheet */

const narrow = window.matchMedia("(max-width: 767px)");

function setRail(open, { focus = true } = {}) {
  const rail = document.getElementById("rail");
  const menu = document.getElementById("menu-toggle");
  const wasOpen = rail.classList.contains("rail--open");
  rail.classList.toggle("rail--open", open);
  document.getElementById("rail-backdrop").hidden = !open;
  menu.setAttribute("aria-expanded", open ? "true" : "false");
  // Off screen the links must not take focus; behind the open sheet nothing should.
  rail.inert = narrow.matches && !open;
  document.querySelector(".main").inert = open;
  if (!focus) return;
  if (open) (rail.querySelector("[aria-current]") || document.getElementById("rail-close")).focus();
  else if (wasOpen) menu.focus();
}

/* -------------------------------------------------------- status/top bar */

function setBanner(nodes) {
  mount(document.getElementById("banners"), [].concat(nodes || []));
}

const JOB_TEXT = {
  watch: "live data", monitor: "live data", "uds-modules": "module search",
  "uds-dtc-all": "code scan", "uds-module-info": "part numbers",
    "uds-read-did": "reading identifiers",
  "uds-capture": "full capture", "reports-dump": "report", connect: "connecting",
  "obd-dtc": "engine codes", "obd-readiness": "self-tests", "obd-pids": "value list",
  "obd-freeze": "freeze frame", "battery-read": "battery read", "battery-sweep": "battery search",
  "repair-scan": "repair scan", "clear-codes-preview": "engine codes",
  "clear-codes": "clearing codes",
};
const SCAN_HOME = { check: () => "#/", scan: () => "#/modules",
  repair: (running) => `#/repairs?id=${running.repair}`, capture: () => "#/capture",
  report: () => "#/reports" };

function setText(id, text) {
  const node = document.getElementById(id);
  if (node.textContent !== text) node.textContent = text;
}

function renderStatus() {
  const dot = document.getElementById("conn-dot");
  const lock = document.getElementById("lock-pill");
  const stop = document.getElementById("stop-btn");
  const connect = document.getElementById("connect-btn");
  if (!state.online || !state.status) {
    dot.dataset.state = state.online ? "idle" : "crit";
    setText("conn-port", state.needsToken ? "Access token needed"
      : state.online ? "Checking…" : "Server not responding");
    setText("conn-proto", state.lastSeen && !state.online
      ? `last seen ${timeOf(state.lastSeen)}` : "—");
    setText("conn-bus", "—");
    lock.hidden = true;
    stop.disabled = true;
    connect.disabled = true;
    return;
  }
  const { health, status } = state.status;
  const adapter = health.adapter || {};
  const attached = Boolean(adapter.attached || status.attached);
  const job = status.job || {};
  const silent = attached && /no vehicle|not connected|adapter only/i.test(adapter.status || "");
  dot.dataset.state = job.busy ? "busy" : silent ? "warn" : attached ? "ok" : "idle";
  setText("conn-port", adapter.port || "No adapter");
  setText("conn-proto", !attached ? "not connected"
    : silent ? "car not answering" : adapter.protocol ? `protocol ${adapter.protocol}`
    : "connected");
  setText("conn-bus", busLabel(status.bus || "can-c"));
  lock.hidden = !job.busy;
  if (job.busy) {
    const live = job.holder === "watch" || job.holder === "monitor";
    setText("lock-pill", `Busy: ${JOB_TEXT[job.holder] || job.holder || "reading"}`);
    // A stream or a scan can outlive its screen; this is the way back to it.
    const home = live ? "#/live" : scans.running
      ? SCAN_HOME[scans.running.kind](scans.running) : null;
    if (home) lock.setAttribute("href", home);
    else lock.removeAttribute("href");
  }
  stop.disabled = !job.busy;
  connect.disabled = false;
  connect.textContent = attached ? "Disconnect" : "Connect";
  connect.dataset.action = attached ? "disconnect" : "connect";
}

async function refreshStatus() {
  try {
    const [health, status] = await Promise.all([api.health(), api.status()]);
    state.status = { health, status };
    state.online = true;
    state.lastSeen = Date.now();
    noteVehicle(status);
    if (state.needsToken) { state.needsToken = false; route(); }
  } catch (error) {
    if (error.httpStatus === 401) {
      state.status = null;
      state.online = true;
      if (!state.needsToken) { state.needsToken = true; route(); }
    } else {
      state.online = false;
    }
  }
  renderStatus();
  renderNav(currentPath());
  updateSafetyChrome();
}

let chromeKey = null;

// The rail subtitle, the top-bar posture badge and the banner region all state
// the actual safety posture, so a screenshot can never imply a write surface
// that is not enabled. Before the server has answered, the posture is unknown.
function updateSafetyChrome() {
  const health = state.status?.health;
  const posture = !health ? "unknown" : health.read_only ? "read-only" : "writes";
  const demo = Boolean(health?.demo ?? state.status?.status?.demo);
  const key = `${posture}:${demo}:${state.online}`;
  if (key === chromeKey) return;   // the region is live: refilling it re-announces it
  chromeKey = key;
  const words = { unknown: "checking", "read-only": "read-only",
    writes: "writes enabled" }[posture];
  const subtitle = document.getElementById("rail-posture");
  subtitle.textContent = words;
  subtitle.dataset.posture = posture;
  const badge = document.getElementById("posture-pill");
  badge.dataset.posture = posture;
  badge.title = {
    unknown: "The server has not said yet whether it can write.",
    "read-only": "This server can read the vehicle, unlock nothing and write nothing.",
    writes: "This server can unlock modules (0x27) and write to them (2E/31), each after a typed "
      + "confirmation.",
  }[posture];
  document.getElementById("posture-text").textContent = words;
  document.getElementById("posture-mark").setAttribute("d", {
    unknown: "M12 8h.01M12 11v5", "read-only": "M9 12l2 2 4-4", writes: "M12 8.5v4.5M12 16h.01",
  }[posture]);
  document.body.dataset.offline = state.online ? "" : "true";
  mount(document.getElementById("safety-banner"),
    demo ? banner("DEMO: this is a made-up car. Nothing on these screens comes from your vehicle.",
      "demo") : null,
    state.online ? null
      : banner("The pacifica-obd server is not responding, so what you see may be "
      + "out of date. Check that it is still running; this page reconnects by itself.", "err"),
    posture === "writes" ? banner("Write mode: this server can change settings in the car. Each "
      + "change asks for a typed confirmation, the car's security gateway may still refuse it, and "
      + "it cannot be undone from here.", "warn")
      : posture === "read-only"
      ? banner("Read-only: this server can read the car but cannot change "
        + "anything in it.", "info") : null);
}

/* ------------------------------------------------------------------ router */

function currentPath() {
  const { path } = parseHash();
  return ALIASES[path] || path;
}

function findLabel(path) {
  for (const [, items] of NAV) {
    for (const item of items) if (item.path === path) return item.label;
  }
  return path.replace(/^\//, "") || "Dashboard";
}

function route() { renderView({ ...parseHash(), path: currentPath() }); }

function pageHead(text) {
  return h("div.view__head", null, h("div", null, h("h1", { text })));
}

// The first screen waits for the first status answer, so no view renders the
// "read-only" or "no bus" default before the truth is known.
const firstStatus = {};
firstStatus.done = new Promise((resolve) => { firstStatus.resolve = resolve; });

async function renderView({ path, params }) {
  const visit = (state.navigation += 1);
  const alive = () => visit === state.navigation;
  // A deep link may pin the theme for this session without persisting it
  // (`#/live?theme=light`), which is what the screenshot harness uses.
  const deepTheme = params.get("theme");
  if (deepTheme && THEMES.includes(deepTheme)) setTheme(deepTheme, false);
  leaveView(state.view);
  state.view = null;
  closeOverlays();
  clearStickyToasts();
  setBanner(null);
  renderNav(path);
  renderViewTitle(path);
  // Each visit renders into its own container: a slow screen that finishes after the
  // user moved on fills a detached node instead of the screen they are looking at.
  const page = h("div.view__page", null, card({ title: "Loading", body: loadingRows(4) }));
  page.classList.toggle("view--prose", PROSE.has(path));
  const main = document.getElementById("view");
  mount(main, page);
  window.scrollTo({ top: 0 });

  await firstStatus.done;
  if (!alive()) return;
  if (state.needsToken) return mountTokenPrompt(page);
  const loader = VIEWS[path];
  if (!loader) {
    mount(page, pageHead("Not found"), card({ body: emptyState({
      icon: "help", title: `No screen for ${path}`,
      hint: "The navigation lists every screen.",
      action: h("a.btn.btn--primary", { href: "#/", text: "Back to the dashboard" }),
    }) }));
    return focusHeading(page, visit);
  }
  try {
    const module = await loader();
    if (!alive()) return;
    const result = await module.render(page, {
      navigate, params, refreshStatus, setBanner, alive,
      get status() { return state.status; },
    });
    if (!alive()) return leaveView(result);
    state.view = result || {};
  } catch (error) {
    if (!alive()) return;
    mount(page, pageHead("Could not load this screen"),
      card({ body: errorState(error, { onRetry: route }) }));
  }
  page.dataset.entering = "";
  page.addEventListener("animationend", () => { delete page.dataset.entering; }, { once: true });
  focusHeading(page, visit);
}

function leaveView(view) {
  if (view?.dispose) { try { view.dispose(); } catch { /* it is being discarded */ } }
}

// Keyboard and screen-reader users land on the new screen's heading. Not on the first
// load (the browser's own start position is right), and not if focus already moved in.
function focusHeading(page, visit) {
  if (visit === 1 || page.contains(document.activeElement)) return;
  const heading = page.querySelector("h1");
  if (!heading) return;
  heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
}

function mountTokenPrompt(page) {
  const token = field({ label: "Access token", type: "password", autocomplete: "off",
    hint: "The server printed a link with the token when it started. Opening that link also works." });
  const form = h("form.stack", null, token,
    h("button.btn.btn--primary", { type: "submit", text: "Continue" }));
  on(form, "submit", async (event) => {
    event.preventDefault();
    setToken(token.querySelector("input").value.trim());
    await refreshStatus();
    if (state.needsToken) toast("The server did not accept that token.", "err");
  });
  mount(page, pageHead("Access token needed"),
    card({ title: "This server is protected", body: form }));
}

function renderViewTitle(path) {
  const label = findLabel(path);
  document.title = `pacifica-obd · ${label}`;
  setText("page-title", label);
}

/* --------------------------------------------------------------- top bar */

function wireTopBar() {
  for (const button of document.querySelectorAll("#theme-toggle [data-theme-choice]")) {
    on(button, "click", () => setTheme(button.dataset.themeChoice));
  }
  const rail = document.getElementById("rail");
  on(document.getElementById("menu-toggle"), "click", () => setRail(true));
  on(document.getElementById("rail-close"), "click", () => setRail(false));
  on(document.getElementById("rail-backdrop"), "click", () => setRail(false));
  on(rail, "keydown", (event) => { if (event.key === "Escape" && narrow.matches) setRail(false); });
  on(rail, "click", (event) => {
    if (narrow.matches && event.target.closest(".rail__link")) setRail(false, { focus: false });
  });
  on(narrow, "change", () => setRail(false, { focus: false }));
  setRail(false, { focus: false });
  on(document.querySelector(".skip-link"), "click", (event) => {
    // The hash router owns the fragment, so the skip link must not navigate.
    event.preventDefault();
    document.getElementById("view").focus();
  });
  on(document.getElementById("stop-btn"), "click", async () => {
    try {
      // A check or scan is several jobs in a row: end all of it, not only this one.
      const scanning = Boolean(scans.running);
      if (scanning) await cancelScan();
      // Ask again: the job that holds the adapter may have changed since the last poll.
      const { job } = await api.status();
      if (job?.holder_id) {
        // Its own cancel may just have ended it.
        await api.cancelJob(job.holder_id).catch((error) => { if (!scanning) throw error; });
        if (!scanning) toast("Stopping…", "warn");
      } else if (!scanning) toast("Nothing is running any more", "info");
    } catch (error) { toast(error.message, "err", 0); }
    refreshStatus();
  });
  on(document.getElementById("connect-btn"), "click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      if (button.dataset.action === "disconnect") await api.disconnect();
      else await api.connect({});
    } catch (error) {
      toast(error.message, "err", 0);
    } finally {
      refreshStatus();
    }
  });
}

/* -------------------------------------------------------------------- boot */

async function boot() {
  window.addEventListener("error", (event) => {
    setBanner(banner(`Script error: ${event.message || "unknown"}`, "err"));
  });
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    setBanner(banner(`Script error: ${reason?.message || String(reason)}`, "err"));
  });
  ingestTokenFromFragment();
  mountAnnouncer();
  wireScans({ refreshStatus });
  applyTheme();
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (state.settings.theme === "system") applyTheme();
  });
  wireTopBar();
  renderStatus();
  updateSafetyChrome();
  onRoute(route);
  await refreshStatus();
  firstStatus.resolve();
  setInterval(refreshStatus, 4000);
  window.addEventListener("resize", () => state.view?.resize?.());
}

boot();
