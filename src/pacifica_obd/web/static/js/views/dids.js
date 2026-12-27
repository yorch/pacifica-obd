// Identifiers (#/dids): read any data identifier (DID) from one module.
// The bundled dataset names many data items but has no numbers for them, so they are
// a reference list, never something to press.

import { h, mount, on } from "../dom.js";
import { api } from "../api.js";
import {
  card, emptyState, errorState, toast, dataTable, field, cellWithCopy, loadingState, readPill,
} from "../components.js";
import { KNOWN_DIDS, busLabel, didLabel } from "../vehicle.js";
import { targetPicker } from "../target.js";

export function render(root, ctx) {
  const selected = new Set(["F190", "F187"]);
  const extra = [];           // identifiers the user typed in
  let shownEcu;               // the module whose offline lists are on screen
  const picker = targetPicker(ctx, { module: ctx.params.get("module") || "7E0",
    bus: ctx.params.get("bus"), onChange: () => loadOffline() });
  const timeoutField = field({ label: "Timeout (ms)", value: "100", mono: true, type: "number" });
  const freeField = field({ label: "Another identifier", placeholder: "4 hex digits", mono: true });
  const freeInput = freeField.querySelector("input");
  const chips = h("div.chips");
  const results = h("div", null, emptyState({ icon: "tag", title: "Nothing read yet",
    hint: "Choose a module and identifiers, then press Read." }));
  const datasetBox = h("div");
  const adaptationsBox = h("div");
  const readButton = h("button.btn.btn--primary", { type: "button", text: "Read the selected ones",
    onClick: () => read([...selected]) });
  const infoButton = h("button.btn", { type: "button", text: "Read the module's identity",
    onClick: () => read(KNOWN_DIDS.map(([did]) => did).filter((did) => did !== "F100")) });

  on(freeInput, "keydown",
    (event) => { if (event.key === "Enter") { event.preventDefault(); add(); } });
  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "DIDs / module info" }),
      h("div.sub", { text: "Reads data identifiers (UDS 0x22) from one module: its part number, its "
        + "software version, or any identifier whose number you know." }))),
    card({ title: "Module and identifiers", body: h("div.stack", null,
      h("div.row", null, picker.fields, timeoutField), chips,
      h("div.row", null, freeField, h("button.btn", { type: "button", text: "Add", onClick: add })),
      h("div.row", null, readButton, infoButton)) }),
    card({ title: "Results", flush: true, body: results }),
    card({ title: "Values this module is known to have (names only, no numbers)", flush: true,
      body: datasetBox }),
    card({ title: "Settings this module is known to have (list only)", flush: true,
      body: adaptationsBox }));

  function renderChips() {
    const all = [...KNOWN_DIDS.map(([did]) => did), ...extra];
    mount(chips, all.map((did) => {
      const label = didLabel(did);
      return h("button.chip", { type: "button", "aria-pressed": selected.has(did) ? "true"
        : "false",
        onClick: (event) => {
          if (!selected.delete(did)) selected.add(did);
          event.currentTarget.setAttribute("aria-pressed", selected.has(did) ? "true" : "false");
        } }, h("span.chip__label.mono", { text: did }),
      label === did ? null : h("span.sub", { text: label }));
    }));
  }

  function add() {
    const did = freeInput.value.trim().toUpperCase().replace(/^0X/, "");
    if (!/^[0-9A-F]{4}$/.test(did)) { toast("An identifier has 4 hex digits, such as F190",
      "warn"); return; }
    if (!KNOWN_DIDS.some(([known]) => known === did) && !extra.includes(did)) extra.push(did);
    selected.add(did);
    freeInput.value = "";
    renderChips();
  }

  async function read(dids) {
    if (!dids.length) { toast("Choose at least one identifier", "warn"); return; }
    readButton.disabled = true;
    infoButton.disabled = true;
    mount(results, loadingState("Asking the module…", { panel: true }));
    try {
      const { module, bus } = picker.require();
      const payload = await api.udsReadDid({ module, bus, dids,
        timeout_ms: Number(timeoutField.querySelector("input").value) || 100 });
      if (ctx.alive()) renderResults(payload);
    } catch (error) {
      if (ctx.alive()) mount(results, errorState(error, { onRetry: () => read(dids) }));
    } finally {
      readButton.disabled = false;
      infoButton.disabled = false;
    }
  }

  function renderResults(payload) {
    mount(results,
      h("div.toolbar", null,
        h("span.sub", { text: `Module ${payload.module}, ${busLabel(payload.bus)}` })),
      dataTable({ rows: payload.dids || [], columns: [
        { key: "did", label: "DID", mono: true },
        { label: "Name", render: (row) => (didLabel(row.did) === row.did ? row.name || "—"
          : didLabel(row.did)) },
        { label: "Result", render: (row) => readPill(row.status) },
        { label: "Text", render: (row) => (row.ascii ? h("span.mono", { text: row.ascii,
          title: "Text reported by the module" }) : "—") },
        { label: "Hex", render: (row) => (row.hex ? cellWithCopy(row.hex) : "—") },
        { label: "Raw reply", render: (row) => (row.raw ? cellWithCopy(row.raw) : "—") }] }));
  }

  /* ------------------------------------------------------- offline lists */

  async function loadOffline() {
    const ecu = picker.current().ecu?.ecu || null;
    if (ecu === shownEcu) return;
    shownEcu = ecu;
    if (!ecu) {
      for (const box of [datasetBox, adaptationsBox]) {
        mount(box, emptyState({ icon: "layers", title: "No list for this ID",
          hint: "Choose a module by name to see what is known about it." }));
      }
      return;
    }
    mount(datasetBox, loadingState("Loading…", { panel: true }));
    mount(adaptationsBox, loadingState("Loading…", { panel: true }));
    // A quick second choice can answer first: only the module still shown may draw.
    const fill = async (box, call, view) => {
      let node;
      try { node = view(await call); } catch (error) { node = errorState(error); }
      if (shownEcu === ecu && ctx.alive()) mount(box, node);
    };
    fill(datasetBox, api.dids(ecu), ({ dids = [] }) => dataTable({ rows: dids,
      empty: "The bundled list has nothing for this module.", columns: [
        { label: "Name", render: (row) => row.name || row.kind || "—" },
        { key: "kind", label: "Kind" }, { key: "unit", label: "Unit" }] }));
    fill(adaptationsBox, api.adaptations(ecu),
      ({ adaptations = [] }) => dataTable({ rows: adaptations,
      empty: "The bundled list has nothing for this module.", columns: [
        { key: "name", label: "Name" }, { key: "group", label: "Group" },
        { key: "request", label: "Request", mono: true }, { key: "bit", label: "Bit", mono: true },
        { key: "size", label: "Size", mono: true },
        { label: "Allowed values", render: (row) => (row.values || []).join(", ")
          || "a number" }] }));
  }

  renderChips();
  picker.ready.then(loadOffline);
  return {};
}
