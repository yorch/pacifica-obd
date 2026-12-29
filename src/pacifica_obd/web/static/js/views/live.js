// Live data (#/live): gauges, bars, numbers and a chart fed by the server's stream,
// with recording, bookmarks, CSV export, layouts and replay of stored sessions.
//
// `samples` is the single source of truth. Pausing, switching the display or picking
// another value only changes what is drawn from it, never what was received.

import { h, clear, mount, on, download } from "../dom.js";
import { api } from "../api.js";
import { openStream } from "../stream.js";
import {
  card, emptyState, toast, banner, gaugeRadial, gaugeBar, digitalReadout, select, checkbox,
  field, icon, confirmDialog,
} from "../components.js";
import { measured, seriesColorValue, sessionLabel, timeOf, whenOf } from "../format.js";
import { adapterIdle } from "../jobs.js";
import { blockedByScan } from "../scans.js";
import { TimeSeriesChart, smallMultiples } from "../charts.js";
import { COMMON_PIDS, KNOWN_DIDS, didLabel, metricUnit, pidLabel, rangeFor } from "../vehicle.js";
import { targetPicker } from "../target.js";

const DEFAULT_PIDS = ["RPM", "SPEED", "COOLANT_TEMP", "ENGINE_LOAD", "CONTROL_MODULE_VOLTAGE"];
const DEFAULT_DIDS = ["F190", "F187"];
const DISPLAYS = ["gauges", "bars", "digital", "chart"];
const TEMPLATE_KEY = "pacifica-obd.gauge-templates";
const MAX_SAMPLES = 50000;
const MAX_REPLAY_SERIES = 12;
const STREAM_JOBS = new Set(["watch", "monitor"]);

function loadTemplates() {
  try { return JSON.parse(localStorage.getItem(TEMPLATE_KEY) || "{}"); } catch { return {}; }
}

function saveTemplates(all) {
  localStorage.setItem(TEMPLATE_KEY, JSON.stringify(all));
}

function csvCell(value) {
  const text = value === null || value === undefined ? "" : String(value);
  return /[",\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

// Why the server ended a stream that nobody stopped here.
const STOPPED = {
  stopped: "Live data was stopped.",
  no_viewers: "Live data stopped by itself because no screen was showing it.",
  recording_limit: "The recording reached its longest length, four hours, and was saved. "
    + "Press Start to begin another.",
};

export function render(root, ctx) {
  let stopReason = null;
  let phase = "idle";          // idle | starting | live | ended | replay
  let stream = null;
  let streamId = null;
  let recording = false;
  let startedAt = null;
  let frozen = false;
  let samples = [];            // [{at, values: {key: entry}}]
  let latest = new Map();      // key -> {entry, at}
  let bookmarks = [];
  let charts = [];
  let instruments = new Map(); // key -> {node, kind}
  let filter = "";

  const source = { mode: "pid", interval: 1000, display: "gauges" };
  let selection = [...DEFAULT_PIDS];
  let available = [];          // [{key, label}]
  let carPids = null;          // the car's own list, once it has been asked
  const meta = new Map();      // key -> {label, unit, name}

  /* ------------------------------------------------------------ controls */

  const sourceSelect = select({ label: "Read from", value: "pid", options: [
    { value: "pid", label: "Engine values (standard OBD-II)" },
    { value: "did", label: "One module (identifiers, UDS)" }] });
  const displaySelect = select({ label: "Show as", value: "gauges", options: [
    { value: "gauges", label: "Gauges" }, { value: "bars", label: "Bars" },
    { value: "digital", label: "Numbers" }, { value: "chart", label: "Chart only" }] });
  const intervalField = field({ label: "Read every (ms)", value: "1000", mono: true,
    type: "number", min: 50 });
  const storeBox = checkbox({ label: "Save to the database", checked: false });
  const target = targetPicker(ctx, { module: "7E0", bus: "can-c" });
  const targetRow = h("div.row", { hidden: true }, target.fields);
  const filterField = field({ label: "Find a value", placeholder: "Type part of a name" });
  const chipsHolder = h("div.chips.chips--picker", { role: "group",
    "aria-label": "Values to read" });
  const freeDid = field({ label: "Add an identifier (DID)", placeholder: "e.g. F190", mono: true });
  const freeRow = h("div.row", { hidden: true }, freeDid,
    h("button.btn.btn--sm", { type: "button", text: "Add", onClick: addFreeDid }));
  const startButton = h("button.btn.btn--primary", { type: "button", id: "live-start",
    text: "Start", onClick: start });

  const recTime = h("span.recording__time", { text: "00:00.0" });
  const recState = h("strong", { id: "rec-state", text: "Not running" });
  const recDetail = h("span.sub", { id: "rec-detail" });
  const button = (text, onClick, extra = "") => h(`button.btn.btn--sm${extra}`,
    { type: "button", text, onClick, disabled: true });
  const bookmarkButton = button("Bookmark", bookmark);
  const freezeButton = button("Pause display", toggleFreeze);
  const clearButton = button("Clear", clearSamples);
  const csvButton = button("Export CSV", exportCsv);
  const stopButton = button("Stop", stop, ".btn--danger");
  const recordBar = h("div.recording", { id: "record-bar" },
    h("span.recording__dot", { "aria-hidden": "true" }), recTime, recState, recDetail,
    h("span.spacer"), bookmarkButton, freezeButton, clearButton, csvButton, stopButton);

  const templateSelect = select({ label: "Saved layout", value: "",
    options: [{ value: "", label: "None" }] });
  const templateName = field({ label: "Save the current layout as", placeholder: "e.g. Warm-up" });
  const replaySelect = select({ label: "Stored session", value: "",
    options: [{ value: "", label: "Loading…" }] });

  const notice = h("div", { id: "live-notice" });
  const instrumentHolder = h("div", { id: "instruments" });
  const legend = h("div.legend");
  const chartHolder = h("div.chart-holder", { id: "chart-holder" });
  const chartWrap = h("div", { hidden: true }, legend, chartHolder);
  const chartEmpty = h("div");

  const pickerOf = (node) => node.querySelector("select, input");

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Live data" }),
      h("div.sub", { text: "Watch values from the car as they change. Choose them, press Start, "
        + "and save the session if you want to look at it again later." }))),
    card({ title: "What to read", body: h("div.stack", null,
      h("div.row", null, sourceSelect, displaySelect, intervalField, storeBox, startButton),
      targetRow, filterField, chipsHolder, freeRow) }),
    card({ title: "Values", body: h("div", null, notice, recordBar, instrumentHolder) }),
    card({ title: "Chart", body: h("div", null, chartEmpty, chartWrap) }),
    card({ title: "Layouts and stored sessions", body: h("div.stack", null,
      h("div.row", null, templateSelect,
        h("button.btn.btn--sm", { type: "button", text: "Use", onClick: useTemplate }),
        h("button.btn.btn--sm.btn--ghost", { type: "button", text: "Delete",
          onClick: deleteTemplate }),
        templateName, h("button.btn.btn--sm", { type: "button", text: "Save",
          onClick: saveTemplate })),
      h("div.row", null, replaySelect,
        h("button.btn.btn--sm", { type: "button", id: "replay-load", text: "Show this session",
          onClick: () => loadReplay(pickerOf(replaySelect).value) }))) }));

  /* -------------------------------------------------------------- picker */

  async function loadPicker() {
    if (source.mode === "did") {
      available = KNOWN_DIDS.map(([key, label]) => ({ key, label }));
    } else if (carPids) {
      available = carPids;
    } else {
      available = COMMON_PIDS.map((key) => ({ key, label: pidLabel(key) }));
      // Only an open adapter that nothing else is using is asked for the exact list.
      if (phase === "idle" && ctx.status?.health?.adapter?.attached) {
        try {
          const { pids } = await api.obdPids();
          carPids = pids.map((row) => ({ key: row.name, label: pidLabel(row.name,
            row.description) }));
          if (source.mode === "pid") available = carPids;
        } catch { /* the common list still works */ }
      }
    }
    if (ctx.alive()) renderChips();
  }

  function labelOf(key) {
    return meta.get(key)?.label || available.find((row) => row.key === key)?.label
      || (source.mode === "did" ? didLabel(key) : pidLabel(key));
  }

  function renderChips() {
    // A selected value that is not in the list (a typed identifier, a replay) stays visible.
    const extra = selection.filter((key) => !available.some((row) => row.key === key))
      .map((key) => ({ key, label: labelOf(key) }));
    const rows = [...extra, ...available].filter((row) => !filter
      || `${row.key} ${row.label}`.toLowerCase().includes(filter));
    const locked = phase === "live" || phase === "starting";
    mount(chipsHolder, rows.length ? null : h("span.sub", { text: "No value matches" }),
      rows.map((row) => {
        const index = selection.indexOf(row.key);
        const active = index >= 0;
        return h("button.chip", { type: "button", "aria-pressed": active ? "true" : "false",
          title: row.key, disabled: locked && !active && !latest.has(row.key),
          onClick: () => toggleSelection(row.key) },
          h("span.chip__swatch", { style: { background: active ? seriesColorValue(index)
            : "var(--idle-line)" } }),
          h("span.chip__label", { text: row.label }),
          active ? icon("check", { size: 12 }) : null);
      }));
  }

  function toggleSelection(key) {
    const focused = document.activeElement?.title;
    selection = selection.includes(key) ? selection.filter((item) => item !== key)
      : [...selection, key];
    renderChips();
    if (focused) [...chipsHolder.children].find((node) => node.title === focused)?.focus();
    renderInstruments();
    renderChart();
  }

  function addFreeDid() {
    const input = pickerOf(freeDid);
    const value = input.value.trim().toUpperCase().replace(/^0X/, "");
    if (!/^[0-9A-F]{4}$/.test(value)) { toast("An identifier has 4 characters, such as F190",
      "err"); return; }
    if (!selection.includes(value)) selection.push(value);
    input.value = "";
    renderChips();
    renderInstruments();
  }

  /* --------------------------------------------------------- instruments */

  function numbersOf(key) {
    return samples.slice(-48).map((sample) => sample.values[key]?.value)
      .filter((value) => typeof value === "number");
  }

  function definitions() {
    return selection.map((key, index) => {
      const info = meta.get(key) || {};
      const values = latest.has(key) ? numbersOf(key) : [];
      const range = rangeFor(info.name || key, info.unit, values);
      return { key, label: labelOf(key), unit: range.unit, range, colour: seriesColorValue(index) };
    });
  }

  function propsOf(def) {
    const seen = latest.get(def.key);
    const { min, max, warn, redline } = def.range;
    return {
      label: def.label, unit: def.unit, value: seen?.entry.value ?? null,
      text: seen?.entry.text ?? null, status: seen?.entry.status || "ok",
      stale: isStale(def.key), min, max, warnAt: warn ?? null, redlineFrom: redline ?? null,
      history: source.display === "digital" ? numbersOf(def.key) : null,
    };
  }

  // Only a value that arrived recently in a running stream is current. Everything else,
  // including every replayed value, is drawn as old.
  function isStale(key) {
    if (phase !== "live") return true;
    const seen = latest.get(key);
    return !seen || Date.now() - seen.at > Math.max(3000, source.interval * 2.5);
  }

  // Words cannot be drawn on a dial, so a text value is always shown as text.
  function kindOf(def) {
    const entry = latest.get(def.key)?.entry;
    if (entry && entry.value === null && entry.text) return "digital";
    return source.display;
  }

  function build(def, count) {
    const kind = kindOf(def);
    const props = propsOf(def);
    const node = kind === "gauges" ? gaugeRadial({ ...props, size: count <= 4 ? "lg" : "md" })
      : kind === "bars" ? gaugeBar(props) : digitalReadout(props);
    node.dataset.signal = def.key;
    return { node, kind, range: `${def.range.min}:${def.range.max}` };
  }

  function renderInstruments() {
    instruments = new Map();
    const defs = definitions();
    if (!defs.length) {
      mount(instrumentHolder, emptyState({ icon: "gauge", title: "No values chosen",
        hint: "Choose one or more values above." }));
      return;
    }
    if (source.display === "chart") { clear(instrumentHolder); return; }
    for (const def of defs) instruments.set(def.key, build(def, defs.length));
    const grid = { gauges: "gauges", bars: "bars", digital: "kpi" }[source.display];
    mount(instrumentHolder, h(`div.grid.grid--${grid}`, null,
      [...instruments.values()].map((item) => item.node)));
  }

  // In place, so the arc eases to the new value and the digits do not flash.
  function updateInstruments() {
    if (frozen || !instruments.size) return;
    const defs = definitions();
    for (const def of defs) {
      const item = instruments.get(def.key);
      if (!item) continue;
      if (item.kind === kindOf(def) && item.range === `${def.range.min}:${def.range.max}`) {
        item.node.update(propsOf(def));
      } else {
        const next = build(def, defs.length);
        item.node.replaceWith(next.node);
        instruments.set(def.key, next);
      }
    }
  }

  /* --------------------------------------------------------------- chart */

  function chartMessage(title, hint) {
    mount(chartEmpty, emptyState({ icon: "activity", title, hint }));
    chartWrap.hidden = true;
  }

  function renderChart() {
    for (const chart of charts.splice(0)) chart.destroy();
    clear(legend);
    clear(chartHolder);
    if (!selection.length) {
      return chartMessage("Nothing to plot", "Choose one or more values above.");
    }
    if (!samples.length) {
      return phase === "live" || phase === "starting"
        ? chartMessage("Waiting for the first reading",
        "The chart appears as soon as the car answers.")
        : chartMessage("Not started", "Press Start to plot the chosen values.");
    }
    const defs = definitions().filter((def) => numbersOf(def.key).length
      || samples.some((sample) => typeof sample.values[def.key]?.value === "number"));
    if (!defs.length) {
      return chartMessage("Nothing to plot yet", "None of the chosen values has sent a number.");
    }
    clear(chartEmpty);
    chartWrap.hidden = false;
    if (defs.length > 6) {
      charts = smallMultiples(chartHolder, defs);
    } else {
      const chart = new TimeSeriesChart(chartHolder, { height: 320 });
      chart.setSeries(defs);
      charts = [chart];
    }
    for (const chart of charts) {
      chart.seed(samples);
      for (const at of bookmarks) chart.bookmark(at / 1000);
    }
  }

  /* ----------------------------------------------------------- streaming */

  function setPhase(next) {
    phase = next;
    const live = phase === "live";
    const busy = live || phase === "starting";
    recordBar.classList.toggle("recording--on", live && recording);
    startButton.disabled = busy;
    startButton.textContent = phase === "starting" ? "Starting…" : live ? "Running" : "Start";
    recState.textContent = {
      idle: "Not running", starting: "Starting…", ended: "Stopped",
        replay: "Stored session, not live",
      live: recording ? "Recording to the database" : "Live, not saved",
    }[phase];
    if (!live) recDetail.textContent = "";
    stopButton.disabled = !live;
    bookmarkButton.disabled = !live;
    freezeButton.disabled = !live;
    for (const node of [sourceSelect, intervalField, storeBox, ...target.fields]) {
      pickerOf(node).disabled = busy;
    }
    updateBufferButtons();
    renderChips();
  }

  function updateBufferButtons() {
    clearButton.disabled = !samples.length;
    csvButton.disabled = !samples.length;
  }

  function forget() {
    samples = [];
    latest = new Map();
    bookmarks = [];
  }

  async function start() {
    if (phase === "live" || phase === "starting" || blockedByScan()) return;
    if (phase === "replay") leaveReplay();
    if (!selection.length) { toast("Choose at least one value first", "warn"); return; }
    const interval = Math.max(50, Number(pickerOf(intervalField).value) || 1000);
    const store = pickerOf(storeBox).checked;
    let body = { values: [...selection], source: "pid", interval_ms: interval, store };
    if (source.mode === "did") {
      try {
        const { module, bus } = target.require();
        body = { dids: [...selection], module, bus, interval_ms: interval, store };
      } catch (error) { toast(error.message, "err"); return; }
    }
    source.interval = interval;
    recording = store;
    clear(notice);
    setPhase("starting");
    if (!samples.length) renderChart();
    try {
      await adapterIdle(ctx);
      if (!ctx.alive()) return;
      const payload = await (source.mode === "did" ? api.monitorStart(body) : api.watchStart(body));
      if (!ctx.alive()) {
        // The user left while it was starting: nobody would see it or stop it.
        api.streamStop(payload.stream_id).catch(() => {});
        return;
      }
      attach(payload.stream_id);
    } catch (error) {
      if (!ctx.alive()) return;
      setPhase(samples.length ? "ended" : "idle");
      mount(notice, banner(`Could not start: ${error.message}`, "err"));
      if (!samples.length) renderChart();
    }
  }

  function attach(id) {
    streamId = id;
    startedAt = Date.now();
    stopReason = null;
    // A gap in the readings is a gap in the line, not a straight line across it.
    if (samples.length) samples.push({ at: startedAt, values: {} });
    setPhase("live");
    stream = openStream(`/api/live/watch/stream/${encodeURIComponent(id)}`, {
      onEvent: onStreamEvent,
      onError: (error, attempt) => {
        if (attempt) recDetail.textContent = `connection lost, trying again (${attempt})`;
      },
      onClose: (reason, error) => ended(reason, error),
    });
    ctx.refreshStatus();
  }

  function onStreamEvent(event, data) {
    if (event === "status" && data.state === "stopped") {
      // The stream closes right after this; `ended` says why.
      stopReason = data.reason;
      return;
    }
    if (event === "error") return ended("error", data?.error || data);
    if (event === "status") {
      if (data.recording !== undefined && data.recording !== recording) {
        recording = Boolean(data.recording);
        setPhase("live");
      }
      if (data.achieved_hz) {
        recDetail.textContent = `${data.samples ?? samples.length} readings · asked for every `
          + `${data.requested_ms} ms, getting one every ${Math.round(1000 / data.achieved_hz)} ms`;
      }
      return;
    }
    if (event !== "sample") return;
    const values = {};
    const parsed = Date.parse(data.t);
    const at = Number.isFinite(parsed) ? parsed : Date.now();
    for (const [raw, entry] of Object.entries(data.values || {})) {
      // A module's values are keyed "7E0:F190"; the screen shows one module at a time.
      const key = data.source === "did" ? raw.split(":").pop() : raw;
      values[key] = { ...measured(typeof entry.value === "number" ? entry.value : null,
                                  entry.unit || metricUnit(key)),
                      text: entry.text ?? null, status: entry.status || "ok" };
      meta.set(key, { name: key, unit: values[key].unit,
        label: data.source === "did" ? didLabel(key) : pidLabel(key) });
      // Staleness is judged by this computer's clock, not the server's.
      latest.set(key, { entry: values[key], at: Date.now() });
    }
    const first = !charts.length;
    samples.push({ at, values });
    if (samples.length > MAX_SAMPLES) samples.splice(0, samples.length - MAX_SAMPLES);
    updateBufferButtons();
    if (data.source && data.source !== source.mode) adopt(data.source, Object.keys(values));
    if (frozen) return;
    if (first) renderChart();
    else for (const chart of charts) chart.update({ at, values });
    updateInstruments();
  }

  // Re-joined a stream this screen did not start: show what it is sending.
  function adopt(mode, keys) {
    source.mode = mode;
    pickerOf(sourceSelect).value = mode;
    selection = keys;
    showSourceControls();
    loadPicker();
    renderInstruments();
  }

  // The one way out of "live", whoever ended it: the user, the server or the network.
  async function ended(reason, error) {
    if (phase !== "live") return;
    const id = streamId;
    stream?.close();
    stream = null;
    streamId = null;
    const last = samples.length ? samples[samples.length - 1].at : null;
    clear(notice);
    setPhase("ended");
    if (frozen) toggleFreeze();
    recDetail.textContent = last ? `last reading at ${timeOf(last)}` : "no readings arrived";
    updateInstruments();
    renderChart();
    ctx.refreshStatus();
    let problem = error?.message || null;
    if (!problem && !last && reason !== "user") {
      // It may have failed before this page was listening; the server keeps the reason.
      try {
        const row = (await api.streams()).streams.find((item) => item.id === id);
        problem = typeof row?.error === "string" ? row.error : row?.error?.message || null;
      } catch { /* there is nothing more to say */ }
    }
    if (!ctx.alive() || phase !== "ended") return;
    if (problem) mount(notice, banner(`Live data stopped: ${problem}`, "err"));
    else if (STOPPED[stopReason]) mount(notice, banner(STOPPED[stopReason], "info"));
  }

  function stop() {
    if (streamId) api.streamStop(streamId).catch((error) => toast(error.message, "err", 0));
    ended("user", null);
  }

  // Recordings go on while the user looks at other screens, so re-join one if it exists.
  async function rejoin() {
    try {
      const { streams } = await api.streams();
      const row = streams.find((item) => STREAM_JOBS.has(item.name) && item.state === "running");
      if (!row || !ctx.alive() || phase !== "idle") return;
      recording = Boolean(row.recording);
      selection = [];
      source.mode = null;           // unknown until the first reading names it
      attach(row.id);
      renderInstruments();
      renderChart();
      mount(notice, banner("This was already running. Press Stop to end it.", "info"));
    } catch { /* the screen works without it */ }
  }

  const clock = setInterval(() => {
    if (phase !== "live") return;
    const ms = Date.now() - startedAt;
    const seconds = Math.floor(ms / 1000);
    const two = (number) => String(number).padStart(2, "0");
    recTime.textContent = `${two(Math.floor(seconds / 60))}:${two(seconds % 60)}.${Math.floor((ms % 1000) / 100)}`;
  }, 200);
  const staleness = setInterval(() => { if (phase === "live") updateInstruments(); }, 1000);

  function bookmark() {
    const at = Date.now();
    bookmarks.push(at);
    for (const chart of charts) chart.bookmark(at / 1000);
    toast(`Bookmarked ${timeOf(at)}`);
  }

  function toggleFreeze() {
    frozen = !frozen;
    freezeButton.textContent = frozen ? "Resume display" : "Pause display";
    if (frozen) toast("Display paused. Readings are still being collected.", "info");
    else { updateInstruments(); renderChart(); }
  }

  function clearSamples() {
    if (phase === "replay") { leaveReplay(); return; }
    forget();
    updateBufferButtons();
    renderInstruments();
    renderChart();
  }

  function exportCsv() {
    const keys = [...new Set(samples.flatMap((sample) => Object.keys(sample.values)))];
    const lines = [["time",
      ...keys.map((key) => `${labelOf(key)}${meta.get(key)?.unit ? ` (${meta.get(key).unit})` : ""}`)]
      .map(csvCell).join(",")];
    for (const { at, values } of samples) {
      if (!Object.keys(values).length) continue;   // the marker between two runs
      const cells = keys.map((key) => values[key]?.value ?? values[key]?.text ?? "");
      lines.push([new Date(at).toISOString(), ...cells].map(csvCell).join(","));
    }
    const demo = ctx.status?.health?.demo ? "DEMO-" : "";
    download(`pacifica-${demo}live-${new Date().toISOString().slice(0, 19).replace(/:/g, "")}.csv`,
      lines.join("\n"), "text/csv");
    toast(samples.length >= MAX_SAMPLES
      ? `Exported the last ${MAX_SAMPLES} readings; older ones were dropped` : "CSV exported");
  }

  /* ------------------------------------------------------------- layouts */

  function layoutName() { return pickerOf(templateSelect).value; }

  function refreshTemplates(selected = "") {
    const names = Object.keys(loadTemplates()[source.mode] || {});
    mount(pickerOf(templateSelect), h("option", { value: "", text: names.length ? "Choose…"
      : "None saved" }),
      names.map((name) => h("option", { value: name, text: name })));
    pickerOf(templateSelect).value = selected;
  }

  function saveTemplate() {
    const name = pickerOf(templateName).value.trim();
    if (!name) { toast("Give the layout a name", "warn"); return; }
    const all = loadTemplates();
    all[source.mode] = { ...all[source.mode], [name]: { selection: [...selection],
      display: source.display, interval: Number(pickerOf(intervalField).value)
        || source.interval } };
    saveTemplates(all);
    refreshTemplates(name);
    toast(`Saved the layout "${name}"`);
  }

  function useTemplate() {
    const template = (loadTemplates()[source.mode] || {})[layoutName()];
    if (!template) return;
    selection = [...template.selection];
    source.display = DISPLAYS.includes(template.display) ? template.display : "gauges";
    pickerOf(displaySelect).value = source.display;
    if (template.interval) pickerOf(intervalField).value = template.interval;
    renderChips();
    renderInstruments();
    renderChart();
  }

  function deleteTemplate() {
    const name = layoutName();
    if (!name) return;
    confirmDialog({ title: "Delete this layout?",
      text: `"${name}" will be removed from this browser.`,
      onConfirm: () => {
        const all = loadTemplates();
        delete all[source.mode]?.[name];
        saveTemplates(all);
        refreshTemplates();
      } });
  }

  /* -------------------------------------------------------------- replay */

  async function loadReplay(sessionId) {
    if (!sessionId) { toast("Choose a session first", "warn"); return; }
    if (phase === "live" || phase === "starting") {
      toast("Stop the live data first", "warn");
      return;
    }
    let payload;
    try {
      payload = await api.dbSeries({ session_id: sessionId, max_points: 2000 });
    } catch (error) { toast(error.message, "err", 0); return; }
    if (!ctx.alive() || phase === "live" || phase === "starting") return;
    const stored = (payload.series || []).filter((serie) => serie.points.length);
    if (!stored.length) { toast("That session has no stored numbers to show", "warn"); return; }
    const shown = stored.slice(0, MAX_REPLAY_SERIES);
    forget();
    const byTime = new Map();
    for (const serie of shown) {
      // Several values can share one identifier (each battery cell), so the name counts too.
      const key = `${serie.id}:${serie.name || ""}`;
      const from = serie.unit || metricUnit(serie.name);
      const { unit } = measured(null, from);
      const label = serie.module === "PCM" ? pidLabel(serie.name)
        : didLabel(serie.name || serie.did);
      meta.set(key, { name: serie.name, unit, label });
      for (const [at, value] of serie.points) {
        if (!byTime.has(at)) byTime.set(at, { at, values: {} });
        const entry = { ...measured(value, from), text: null, status: "ok" };
        byTime.get(at).values[key] = entry;
        latest.set(key, { entry, at });
      }
    }
    samples = [...byTime.values()].sort((a, b) => a.at - b.at);
    selection = [...latest.keys()];
    setPhase("replay");
    const more = stored.length > shown.length
      ? ` Showing the first ${shown.length} of ${stored.length} values.` : "";
    mount(notice,
      banner(`REPLAY: session #${sessionId}, recorded ${whenOf(samples[0].at)}. These are `
      + `stored values, not what the car is doing now. The gauges show the last one of each.${more}`,
      "warn", h("button.btn.btn--sm", { type: "button", text: "Close replay",
        onClick: leaveReplay })));
    renderInstruments();
    renderChart();
  }

  function leaveReplay() {
    forget();
    selection = source.mode === "did" ? [...DEFAULT_DIDS] : [...DEFAULT_PIDS];
    clear(notice);
    setPhase("idle");
    renderInstruments();
    renderChart();
  }

  async function loadSessions() {
    try {
      const { rows } = await api.dbTable("sessions", { limit: 200, order: "id", dir: "desc" });
      const recorded = rows.filter((row) => (row.sample_count === undefined
        ? STREAM_JOBS.has(row.command) || row.command === "battery-read" : row.sample_count > 0));
      mount(pickerOf(replaySelect),
        h("option", { value: "", text: recorded.length ? "Choose…" : "No recordings stored yet" }),
        recorded.map((row) => h("option", { value: row.id, text: sessionLabel(row) })));
    } catch {
      mount(pickerOf(replaySelect), h("option", { value: "", text: "Could not load the list" }));
    }
  }

  /* -------------------------------------------------------------- wiring */

  function showSourceControls() {
    targetRow.hidden = source.mode !== "did";
    freeRow.hidden = source.mode !== "did";
    refreshTemplates();
  }

  on(pickerOf(sourceSelect), "change", (event) => {
    source.mode = event.target.value;
    selection = source.mode === "pid" ? [...DEFAULT_PIDS] : [...DEFAULT_DIDS];
    forget();
    clear(notice);
    setPhase("idle");
    showSourceControls();
    loadPicker();
    renderInstruments();
    renderChart();
  });
  on(pickerOf(displaySelect), "change", (event) => {
    source.display = event.target.value;
    renderInstruments();
  });
  on(pickerOf(filterField), "input", (event) => {
    filter = event.target.value.trim().toLowerCase();
    renderChips();
  });

  // A link may choose the display or open a stored session. It never starts a stream.
  const display = ctx.params.get("display");
  if (DISPLAYS.includes(display)) { source.display = display; pickerOf(displaySelect).value = display; }
  showSourceControls();
  setPhase("idle");
  renderInstruments();
  renderChart();
  const replay = ctx.params.get("replay");
  // Asking the car for its value list needs the adapter, so look for a stream first.
  (replay && /^\d+$/.test(replay) ? loadReplay(replay) : rejoin()).then(() => {
    if (ctx.alive() && source.mode) loadPicker();
  });
  loadSessions();

  return {
    dispose() {
      clearInterval(clock);
      clearInterval(staleness);
      stream?.close();
      // Leaving ends a stream nobody else watches. A recording goes on until it is
      // stopped here or from the top bar, which shows it on every screen.
      if (streamId && !recording) {
        api.streamStop(streamId).catch(() => {}).then(ctx.refreshStatus);
      } else if (streamId) toast("Still recording. Use Stop at the top to end it.", "info", 6000);
      for (const chart of charts) chart.destroy();
    },
    resize() { for (const chart of charts) chart.resize(); },
  };
}
