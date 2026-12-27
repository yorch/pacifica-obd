// Hybrid battery (#/battery): is the high-voltage pack healthy? The spread between the
// strongest and weakest cell with a plain verdict, a bar per cell, and the pack's
// voltage, charge, temperature and current.
//
// Which identifiers (DIDs) hold those values is not published, so the map ships
// unverified and the screen says so. The user can search for them and confirm one by
// hand in the Raw console.

import { h, clear, mount, on } from "../dom.js";
import { api } from "../api.js";
import {
  card, kpi, emptyState, errorState, toast, banner, field, select, checkbox, loadingState,
  verdict, tonePill, dataTable, progressBar, readPill,
} from "../components.js";
import { escapeControls, numberText, readText, timeOf } from "../format.js";
import { createTask, scanFraction } from "../jobs.js";
import { blockedByScan } from "../scans.js";
import { parseId } from "../target.js";
import { busOptions, loadModuleMap } from "../vehicle.js";

export function render(root, ctx) {
  const state = { schema: null, preset: null, snapshot: null, busy: false, readAt: null,
    sweep: null,
                  record: ["1", "true"].includes(ctx.params.get("record")) };

  const head = h("div.view__head", null,
    h("div", null, h("h1", { text: "Hybrid battery" }),
      h("div.sub", { text: "The high-voltage battery of a plug-in hybrid: how even its cells are, "
        + "its charge and its temperature. Gas models do not have one." })),
    h("div.row", null,
      h("button.btn.btn--primary", { type: "button", text: "Read the battery",
        onClick: () => read() })));

  const noticeHolder = h("div");
  const heroHolder = h("div");
  const chartHolder = h("div");
  const controlsHolder = h("div");
  const sweepHolder = h("div");
  const sweepResults = h("div.stack");
  const sweepProgress = progressBar();
  const sweepProgressBox = h("div", { hidden: true }, sweepProgress);
  let sweepUseButton = null;
  let sweepRunButton = null;
  let sweepCancelButton = null;
  const sweepTask = createTask(ctx, {
    onProgress(event) {
      const done = scanFraction(event);
      if (done !== null) sweepProgress.update(done);
    },
  });

  mount(root, head, heroHolder, chartHolder, noticeHolder, controlsHolder, sweepHolder);

  const readButton = head.querySelector(".btn--primary");

  load();

  return {};

  /* -------------------------------------------------------------- schema */

  async function load() {
    try {
      const schema = await api.batterySchema();
      if (!ctx.alive()) return;
      state.schema = schema;
      state.preset = { ...schema.preset };
      renderNotice();
      renderControls();
      renderSweep();
      renderEmpty();
    } catch (error) {
      mount(heroHolder, card({ title: "Could not load this screen",
        body: errorState(error, { onRetry: load }) }));
    }
  }

  function renderNotice() {
    const notes = state.schema?.notes || [];
    mount(noticeHolder, card({ title: "Before you trust these numbers",
      actions: tonePill("not verified", "untested"),
      body: h("div.stack", null,
        banner("Where this car keeps its battery values is not officially known, so the addresses "
          + "below are unconfirmed. A wrong one may show nothing, or show the wrong value.",
          "warn"),
        h("details.module", null,
          h("summary", null, h("span", { text: "Technical details and how to confirm one" })),
          h("div.module-body", null,
            h("ul", null, notes.map((note) => h("li", { text: escapeControls(note) }))),
            h("p.sub", null, "To confirm one, send ", h("code.mono", { text: "22 <DID>" }),
              " in the ",
              h("a", { href: "#/raw", text: "Raw console" }),
                " and compare the reply with the chart.")))) }));
  }

  /* ------------------------------------------------------------- controls */

  function renderControls() {
    const schema = state.schema || {};
    const preset = state.preset || {};
    const cellsDid = field({ id: "batt-cells-did", label: "Cell voltages (DID)", mono: true,
      value: preset.cells_did || "", placeholder: "e.g. F40C" });
    const firstIndex = field({ id: "batt-first", label: "Number of the first cell", mono: true,
      type: "number",
      value: String(preset.first_cell_index ?? 1) });
    const count = field({ id: "batt-count", label: "Number of cells (1–96)", mono: true,
      type: "number",
      value: String(preset.count ?? 0), max: 96 });
    const scale = field({ id: "batt-scale", label: "Cell scale (mV per count)", mono: true,
      type: "number",
      value: String(preset.scale ?? 1),
        hint: "Each cell is assumed to be one 16-bit number, high byte first."});
    const packDid = field({ id: "batt-pack-did", label: "Pack voltage (DID)", mono: true,
      value: preset.pack_voltage_did || "", placeholder: "optional" });
    const packScale = field({ id: "batt-pack-scale", label: "Pack scale (V per count)", mono: true,
      type: "number",
      value: String(preset.pack_voltage_scale ?? 0.1) });
    const socDid = field({ id: "batt-soc-did", label: "Charge level (DID)", mono: true,
      value: preset.soc_did || "", placeholder: "optional" });
    const socScale = field({ id: "batt-soc-scale", label: "Charge scale (% per count)", mono: true,
      type: "number",
      value: String(preset.soc_scale ?? 0.5) });
    const tempDid = field({ id: "batt-temp-did", label: "Temperature (DID)", mono: true,
      value: preset.temp_did || "", placeholder: "optional" });
    const tempScale = field({ id: "batt-temp-scale", label: "Temperature scale (°C per count)",
      mono: true, type: "number",
      value: String(preset.temp_scale ?? 1) });
    const currentDid = field({ id: "batt-current-did", label: "Current (DID)", mono: true,
      value: preset.current_did || "", placeholder: "optional" });
    const currentScale = field({ id: "batt-current-scale", label: "Current scale (A per count)",
      mono: true,
      type: "number", value: String(preset.current_scale ?? 0.1) });
    const currentSigned = checkbox({ id: "batt-current-signed",
      checked: preset.current_signed !== false,
      label: "Current can be negative (charging and driving have opposite signs)" });
    const moduleField = field({ id: "batt-module", label: "Battery module (request ID)", mono: true,
      value: preset.module || schema.module?.bpcm || "7E7" });
    const socModuleField = field({ id: "batt-soc-module",
      label: "Hybrid control module (request ID)", mono: true,
      value: preset.soc_module || schema.module?.hcp || "7E2" });
    const timeoutField = field({ id: "batt-timeout", label: "Timeout (ms)", mono: true,
      type: "number", value: "100" });
    const recordBox = checkbox({ id: "batt-record", label: "Save each reading to the database",
      checked: state.record });
    on(recordBox.querySelector("input"), "change",
      (event) => { state.record = event.target.checked; });

    const saveButton = h("button.btn", { type: "button", text: "Save these addresses",
      onClick: () => savePreset() });

    mount(controlsHolder, card({
      title: "Where to read each value (DID map)",
      actions: h("div.row", null, saveButton),
      body: h("div.stack", null,
        h("div.grid.grid--form", null, cellsDid, scale, firstIndex, count),
        h("div.grid.grid--form", null, packDid, packScale, socDid, socScale, tempDid, tempScale,
          currentDid, currentScale),
        currentSigned,
        h("div.grid.grid--form", null, moduleField, socModuleField, timeoutField),
        recordBox),
    }));
  }

  function currentPreset() {
    const value = (id) => document.getElementById(id)?.value ?? "";
    const number = (id, fallback) => {
      const text = value(id);
      const parsed = Number(text);
      return text === "" || Number.isNaN(parsed) ? fallback : parsed;
    };
    return {
      cells_did: value("batt-cells-did").trim().toUpperCase().replace(/^0X/, "") || null,
      first_cell_index: number("batt-first", 1),
      count: number("batt-count", 0),
      scale: number("batt-scale", 1),
      pack_voltage_did: value("batt-pack-did").trim().toUpperCase().replace(/^0X/, "") || null,
      pack_voltage_scale: number("batt-pack-scale", 0.1),
      soc_did: value("batt-soc-did").trim().toUpperCase().replace(/^0X/, "") || null,
      soc_scale: number("batt-soc-scale", 0.5),
      temp_did: value("batt-temp-did").trim().toUpperCase().replace(/^0X/, "") || null,
      temp_scale: number("batt-temp-scale", 1),
      current_did: value("batt-current-did").trim().toUpperCase().replace(/^0X/, "") || null,
      current_scale: number("batt-current-scale", 0.1),
      current_signed: document.getElementById("batt-current-signed")?.checked !== false,
      module: value("batt-module").trim().toUpperCase() || "7E7",
      soc_module: value("batt-soc-module").trim().toUpperCase() || "7E2",
    };
  }

  async function savePreset() {
    try {
      const result = await api.batteryPreset(currentPreset());
      state.preset = result.preset;
      toast(result.saved ? "Saved" : "The values are valid, but the file could not be written",
        result.saved ? "ok" : "warn");
    } catch (error) {
      toast(error.message, "err", 0);
    }
  }

  /* ------------------------------------------------------------- DID sweep */

  // A bounded, read-only search of one module (`10 03`, then `22 <DID>` for each
  // identifier). The server guesses what each reply is; the guesses only fill the form
  // above when the user asks.
  function renderSweep() {
    const module = state.preset?.module || state.schema?.module?.bpcm || "7E7";
    const moduleField = field({ id: "batt-sweep-module", label: "Module (request ID)", mono: true,
      value: module });
    const busField = select({ id: "batt-sweep-bus", label: "Network",
      value: state.schema?.module?.bus || "can-c", options: busOptions() });
    // An id asked on the wrong network reaches nothing and looks like a silent module.
    on(moduleField.querySelector("input"), "change", async (event) => {
      const id = parseId(event.target.value);
      const map = await loadModuleMap().catch(() => null);
      const known = Object.entries(map?.bundled || {})
        .filter(([, rows]) => rows.some((row) => row.request === id)).map(([bus]) => bus);
      if (known.length === 1) busField.querySelector("select").value = known[0];
    });
    const startField = field({ id: "batt-sweep-start", label: "First DID", mono: true,
      value: "F200" });
    const endField = field({ id: "batt-sweep-end", label: "Last DID", mono: true, value: "F2FF" });
    const stepField = field({ id: "batt-sweep-step", label: "Step", mono: true, type: "number",
      value: "1", min: 1 });
    const timeoutField = field({ id: "batt-sweep-timeout", label: "Timeout (ms)", mono: true,
      type: "number", value: "100" });
    sweepUseButton = h("button.btn", { type: "button", text: "Fill the form with the best guesses",
      disabled: !canUse(), onClick: () => applyProposedPreset() });
    sweepRunButton = h("button.btn", { type: "button", text: "Search", onClick: () => discover() });
    sweepCancelButton = h("button.btn.btn--danger", { type: "button", id: "batt-sweep-cancel",
      text: "Cancel",
      disabled: true, onClick: () => sweepTask.cancel() });

    mount(sweepHolder, card({
      title: "Find the addresses",
      actions: h("div.row", null, sweepUseButton),
      body: h("div.stack", null,
        h("p.sub", { text: "Asks one module for every identifier in a range and guesses what each "
          + "reply "
          + "is. It only reads (10 03, then 22 <DID>); replies it cannot recognise stay unknown." }),
        h("div.row", null, moduleField, busField, startField, endField, stepField, timeoutField),
        h("div.row", null, sweepRunButton, sweepCancelButton),
        sweepProgressBox, sweepResults),
    }));
    renderSweepResults();
  }

  // The battery read only asks on its own network, so guesses from another are no use to it.
  function canUse() {
    const sweep = state.sweep;
    return Boolean(sweep?.preset?.available
      && sweep.bus === (state.schema?.module?.bus || "can-c"));
  }

  function didValue(id, fallback) {
    const text = (document.getElementById(id)?.value || "").trim();
    return text || fallback;
  }

  async function discover() {
    if (sweepTask.running || blockedByScan()) return;
    sweepTask.begin();
    sweepUseButton.disabled = true;
    sweepRunButton.disabled = true;
    sweepCancelButton.disabled = false;
    sweepProgress.update(0);
    sweepProgressBox.hidden = false;
    mount(sweepResults, loadingState("Asking the module…"));
    try {
      const sweep = await sweepTask.step("battery-sweep", () => api.batterySweep({
        module: didValue("batt-sweep-module", state.preset?.module || "7E7"),
        bus: didValue("batt-sweep-bus", "can-c"),
        start: didValue("batt-sweep-start", "F200").toUpperCase().replace(/^0X/, ""),
        end: didValue("batt-sweep-end", "F2FF").toUpperCase().replace(/^0X/, ""),
        step: Number(didValue("batt-sweep-step", "1")),
        timeout_ms: Number(didValue("batt-sweep-timeout", "100")),
      }));
      if (!ctx.alive()) return;
      if (sweep) state.sweep = sweep;
      renderSweepResults();
    } catch (error) {
      if (ctx.alive()) mount(sweepResults, errorState(error, { onRetry: discover }));
    } finally {
      sweepTask.end();
      sweepProgressBox.hidden = true;
      sweepRunButton.disabled = false;
      sweepCancelButton.disabled = true;
      sweepUseButton.disabled = !canUse();
    }
  }

  function renderSweepResults() {
    clear(sweepResults);
    const sweep = state.sweep;
    if (!sweepUseButton) return;
    sweepUseButton.disabled = !canUse();
    if (!sweep) {
      sweepResults.appendChild(h("p.sub", { text: "Not searched yet." }));
      return;
    }
    if (sweep.cancelled) {
      sweepResults.appendChild(banner("Stopped early, so only part of the range was searched.",
        "warn"));
    }
    if (sweep.plan) {
      sweepResults.appendChild(h("p.sub", {
        text: `${sweep.answered ?? 0} of ${sweep.plan.count} identifiers answered.` }));
    }
    const suggestion = sweep.preset || {};
    if (suggestion.available && suggestion.preset) {
      const preset = suggestion.preset;
      sweepResults.appendChild(banner(
        `Best guesses: cells ${preset.cells_did || "none"} (${preset.count || 0} × `
          + `${preset.scale}), `
        + `pack voltage ${preset.pack_voltage_did || "none"}, charge ${preset.soc_did || "none"}. `
        + "Confirm each one before trusting it.", "info"));
    } else {
      sweepResults.appendChild(banner(
        "No reply was clearly a battery value.", "warn"));
    }
    for (const note of suggestion.notes || []) {
      sweepResults.appendChild(h("p.sub", { text: note }));
    }

    const groups = new Map();
    for (const entry of sweep.dids || []) {
      const kind = entry.verdict && entry.verdict.kind !== "unknown"
        ? entry.verdict.kind
        : ({ ok: "unclassified", negative: "refused" }[entry.status] || "no response");
      if (!groups.has(kind)) groups.set(kind, []);
      groups.get(kind).push(entry);
    }
    // Answering groups first (most interesting), the silent tail folded away.
    const ordered = [...groups.entries()].sort(([a], [b]) => {
      if ((a === "no response") !== (b === "no response")) return a === "no response" ? 1 : -1;
      return a.localeCompare(b);
    });
    for (const [kind, rows] of ordered) {
      const table = dataTable({
        columns: [
          { key: "did", label: "DID", mono: true },
          { label: "Result", render: (row) => readPill(row.status) },
          { key: "hex", label: "Reply", mono: true, render: (row) => replyText(row.hex) },
          { key: "confidence", label: "Confidence", render: (row) => row.verdict?.confidence
            || "—" },
          { key: "reason", label: "Why", render: (row) => row.verdict?.reason || "" },
        ],
        rows,
        empty: "none",
      });
      const label = `${kind.replace(/_/g, " ")} · ${rows.length} DID${rows.length === 1 ? "" : "s"}`;
      if (kind === "no response") {
        sweepResults.appendChild(h("details.module", null,
          h("summary", null, h("span", { text: label })),
          table));
      } else {
        sweepResults.appendChild(h("h3", { text: label }));
        sweepResults.appendChild(table);
      }
    }
  }

  function replyText(hex) {
    const text = escapeControls(hex || "");
    if (!text) return "—";
    return h("span", { title: text, text: text.length > 40 ? `${text.slice(0, 40)}…` : text });
  }

  function applyProposedPreset() {
    const preset = state.sweep?.preset?.preset;
    if (!preset) { toast("There is no good guess to use", "warn"); return; }
    const module = state.sweep.module;
    const before = document.getElementById("batt-module")?.value.trim().toUpperCase();
    const set = (id, value) => {
      const node = document.getElementById(id);
      if (node && value !== null && value !== undefined) node.value = String(value);
    };
    // A value the search did not find keeps the address the user has. It is not a
    // reason to erase one that works.
    const kept = [];
    const use = (did, name, id, others) => {
      if (!did) {
        if (document.getElementById(id)?.value) kept.push(name);
        return;
      }
      set(id, did);
      for (const [other, value] of others) set(other, value);
    };
    use(preset.cells_did, "cell voltages", "batt-cells-did",
      [["batt-count", preset.count], ["batt-scale", preset.scale]]);
    use(preset.pack_voltage_did, "pack voltage", "batt-pack-did",
      [["batt-pack-scale", preset.pack_voltage_scale]]);
    use(preset.soc_did, "charge level", "batt-soc-did", [["batt-soc-scale", preset.soc_scale],
      ["batt-soc-module", module]]);
    use(preset.temp_did, "temperature", "batt-temp-did", [["batt-temp-scale", preset.temp_scale]]);
    // An address only means something in the module it was found in.
    const moved = module !== before
      && (preset.cells_did || preset.pack_voltage_did || preset.temp_did);
    if (moved) set("batt-module", module);
    if (kept.length) {
      toast(`Not found, so left as it was: ${kept.join(", ")}.${moved
        ? ` The battery module is now ${module}, so check these.` : ""}`, moved ? "warn" : "info");
    }
    const ambiguous = Object.values(state.sweep.preset.confidence || {}).includes("ambiguous");
    toast(ambiguous
      ? "Form filled. Some guesses have more than one candidate, so confirm them first"
      : "Form filled with the best guesses", ambiguous ? "warn" : "ok");
  }

  /* ------------------------------------------------------------------ read */

  async function read() {
    if (state.busy) { return; }
    state.busy = true;
    readButton.disabled = true;
    state.readAt = new Date().toISOString();
    const body = { preset: currentPreset(), store: state.record,
      timeout_ms: Number(document.getElementById("batt-timeout")?.value || 100) };
    mount(heroHolder, card({ title: "Reading the battery…",
      body: loadingState("Asking the battery computer…") }));
    clear(chartHolder);
    try {
      state.snapshot = await api.batteryRead(body);
      if (!ctx.alive()) return;
      renderSnapshot();
    } catch (error) {
      if (ctx.alive()) mount(heroHolder, card({ title: "The battery could not be read",
        body: errorState(error, { onRetry: read }) }));
    } finally {
      state.busy = false;
      readButton.disabled = false;
    }
  }

  function renderEmpty() {
    mount(heroHolder, card({
      title: "Not read yet",
      body: emptyState({ icon: "gauge", title: "Press Read the battery",
        hint: "Connect to the car with the ignition on first. The read takes a few seconds and "
          + "changes nothing in the car." }),
    }));
    clear(chartHolder);
  }

  /* -------------------------------------------------------------- render */

  function verdictCard(snapshot) {
    const pack = snapshot.verdict || { band: "unknown", text: "" };
    const kind = { balanced: "ok", watch: "warn", imbalanced: "warn", severe: "crit",
                   incomplete: "warn", unknown: "warn" }[pack.band] || "warn";
    const imbalance = snapshot.imbalance_mv;
    const cells = snapshot.cells || {};
    return verdict({
      kind,
      eyebrow: "Difference between strongest and weakest cell",
      word: imbalance === null || imbalance === undefined ? "Not known"
        : `${numberText(imbalance)} mV`,
      meta: cells.values_mv?.length ? `across ${cells.values_mv.length} cells (max − min)` : null,
      body: h("p", { text: pack.text }),
      aside: pack.note || "Compare it only with the car at rest.",
    });
  }

  function statCards(snapshot) {
    const pack = snapshot.pack_voltage || {};
    const soc = snapshot.soc || {};
    const temps = snapshot.temperature || {};
    const current = snapshot.current || {};
    const foot = (item) => {
      const source = item.source === "cells_sum" ? "sum of the cells" : item.did ? `DID ${item.did}`
        : "no address set";
      return h("span.sub", { text: item.did && item.status && item.status !== "ok"
        ? `${readText(item.status)} · ${source}` : source });
    };
    return h("div.grid.grid--kpi", null,
      kpi({ label: "Pack voltage", value: pack.value, unit: pack.value === null ? "" : "V",
        foot: foot(pack) }),
      kpi({ label: "Charge", value: soc.value, unit: soc.value === null ? "" : "%",
        foot: foot(soc) }),
      kpi({ label: "Coldest cell", value: temps.min_c, unit: temps.min_c === null ? "" : "°C",
        foot: foot(temps) }),
      kpi({ label: "Warmest cell", value: temps.max_c, unit: temps.max_c === null ? "" : "°C",
        foot: foot(temps) }),
      current.did ? kpi({ label: "Current", value: current.value, unit: "A", foot: foot(current) })
        : null,
    );
  }

  function renderSnapshot() {
    const snapshot = state.snapshot;
    const cells = snapshot.cells || {};
    mount(heroHolder, null,
      h("div.grid.grid--2", null,
        card({ body: verdictCard(snapshot) }),
        card({ body: statCards(snapshot) })),
      snapshot.warnings?.length
        ? h("div.stack", null, snapshot.warnings.map((warning) => banner(warning, "warn")))
        : null,
      snapshot.recorded
        ? banner(`Saved as session #${snapshot.recorded.session_id}.`, "ok")
        : null);

    clear(chartHolder);
    if (!cells.values_mv?.length) {
      chartHolder.appendChild(card({
        title: "No cell voltages",
        body: h("div", null,
          banner(cellMissReason(cells), "warn"),
          h("p.sub", { text: "Enter the address of the cell voltages below, or search for it." })),
      }));
      return;
    }
    chartHolder.appendChild(card({
      title: "Voltage of each cell (mV)",
      meta: `${state.readAt ? `read ${timeOf(state.readAt)} · ` : ""}${cells.values_mv.length} `
        + `cells · average ${numberText(cells.mean_mv)} mV · lowest `
        + `${numberText(cells.min_mv, 0)} (cell ${cells.min_index}) · highest `
        + `${numberText(cells.max_mv, 0)} (cell ${cells.max_index})`,
      body: h("div", null, cellChart(cells)),
    }));
  }

  function cellMissReason(cells) {
    if (cells.did && cells.status && cells.status !== "ok") {
      return `The cell voltages could not be read: ${readText(cells.status).toLowerCase()} (DID `
        + `${cells.did}).`;
    }
    return "No address is set for the cell voltages, so they were not read.";
  }
}

/* ---------------------------------------------------------------- chart */

// A per-cell bar chart in SVG (no chart dependency needed — uPlot is a
// time-series engine). One bar per cell in pack order so a weak cell can be
// located by position; the pack mean is a dashed line; the min and max are
// marked; and any cell more than `away_mv` from the mean is tinted.
function cellChart(cells) {
  const values = cells.values_mv || [];
  const index = cells.index || values.map((_, i) => i + 1);
  const n = values.length;
  const height = 240;
  const padL = 44, padR = 16, padT = 18, padB = 30;
  // As wide as the card, so the labels are drawn at their real size.
  const width = Math.max(window.innerWidth < 760 ? 380 : 1080, padL + padR + n * 13);
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const mean = cells.mean_mv;
  const lo = cells.min_mv, hi = cells.max_mv;
  const span = (hi - lo) || 1;
  const yLo = lo - span * 0.25;
  const yHi = hi + span * 0.25;
  const yAt = (value) => padT + plotH * (1 - (value - yLo) / (yHi - yLo));
  const xAt = (i) => padL + plotW * ((i + 0.5) / n);
  const barW = Math.max(3, (plotW / n) * 0.72);

  const children = [];
  // Three horizontal gridlines with mV labels.
  for (let step = 0; step <= 3; step += 1) {
    const value = yLo + (yHi - yLo) * (step / 3);
    const y = yAt(value);
    children.push(h("line", { class: "batt-grid", x1: padL, y1: y, x2: width - padR, y2: y }));
    children.push(h("text", { class: "batt-axis", x: padL - 6, y: y + 3, "text-anchor": "end",
      text: numberText(value, 0) }));
  }
  // Bars. A tiny column is drawn as a rounded path so a value exactly on the
  // baseline is still visible.
  values.forEach((value, i) => {
    const x = xAt(i) - barW / 2;
    const y = yAt(Math.min(value, yHi));
    const barH = Math.max(2, (yAt(yLo) - y));
    const away = Math.abs(value - mean) > cells.away_mv;
    let cls = "batt-bar";
    if (away) cls += " batt-bar--away";
    if (index[i] === cells.min_index) cls += " batt-bar--min";
    if (index[i] === cells.max_index) cls += " batt-bar--max";
    children.push(h("path", {
      class: cls,
      d: `M ${x.toFixed(1)} ${(y + barH).toFixed(1)} h ${barW.toFixed(1)} v ${(-barH).toFixed(1)} `
        + `h ${(-barW).toFixed(1)} z`,
    }));
  });
  // The mean line, drawn last so it sits above the bars.
  if (mean !== null && mean !== undefined) {
    const y = yAt(mean);
    children.push(h("line", { class: "batt-mean", x1: padL, y1: y, x2: width - padR, y2: y }));
    children.push(h("text", { class: "batt-mean-label", x: padL + 2, y: padT - 5,
      "text-anchor": "start", text: `average ${numberText(mean)}` }));
  }
  // Min / max markers (the numbers are in the card caption, so a label can
  // never sit on the bar it describes).
  for (const [key, value] of [["min", cells.min_mv], ["max", cells.max_mv]]) {
    const i = key === "min" ? index.indexOf(cells.min_index) : index.indexOf(cells.max_index);
    if (i < 0) continue;
    children.push(h("circle", { class: `batt-mark batt-mark--${key}`, cx: xAt(i), cy: yAt(value),
      r: 3.4 }));
  }
  // Cell-index axis: a label every few cells so the axis never turns to soup.
  const every = Math.max(1, Math.ceil(n / 12));
  values.forEach((_, i) => {
    if ((i + 1) % every && i !== n - 1) return;
    children.push(h("text", { class: "batt-axis", x: xAt(i), y: height - 10,
      "text-anchor": "middle",
      text: String(index[i]) }));
  });

  const svg = h("svg", { class: "batt-chart", viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "xMidYMid meet", role: "img",
    "aria-label": `Per-cell voltages: ${n} cells, mean ${numberText(mean)} mV, min `
      + `${numberText(lo)} mV, max ${numberText(hi)} mV.` },
    ...children);

  return h("div", null,
    svg,
    h("div.batt-legend", null,
      h("span.batt-legend__item", null, h("span.batt-swatch"), h("span", { text: "cell" })),
      h("span.batt-legend__item", null, h("span.batt-swatch.batt-swatch--away"),
        h("span", { text: `more than ${cells.away_mv} mV from the average` })),
      h("span.batt-legend__item", null, h("span.batt-swatch.batt-swatch--min"),
        h("span", { text: "lowest" })),
      h("span.batt-legend__item", null, h("span.batt-swatch.batt-swatch--max"),
        h("span", { text: "highest" })),
      h("span.sub", { text: "in pack order, so a weak cell can be located" })));
}
