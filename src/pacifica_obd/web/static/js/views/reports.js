// Reports (#/reports): make a report from the car or from a saved session, look at it,
// print or download it, and compare two saved code scans. A report from the car is made in
// scans.js, so leaving the screen does not stop it.

import { h, mount, downloadBlob } from "../dom.js";
import { api, rawResponse } from "../api.js";
import {
  card, pill, tonePill, emptyState, errorState, toast, banner, dataTable, field, select,
  checkbox, loadingState, progressBar, vinConflict,
  stateText,
} from "../components.js";
import { clockOf, countText, dateTimeOf, plainError, sessionLabel, whenOf } from "../format.js";
import { cancelScan, runReport, scans, subscribe } from "../scans.js";
import { busOptions, didLabel, moduleNamer } from "../vehicle.js";

const FORMATS = ["html", "json", "xml"];
// Text typed for a summary and not put on its page yet, by report ID.
const drafts = new Map();
const saving = new Map();       // text on its way to the server, by report ID
// The last comparison: {a, b, diff}. Like an open report, it is there on return.
let compared = null;

export function render(root, ctx) {
  const control = (node) => node.querySelector("select, input");
  const making = () => scans.running?.kind === "report";
  const given = (making() ? scans.running : scans.report)?.options || {};
  const busField = select({ label: "Network", value: given.bus || "both",
    options: busOptions({ both: true }) });
  const startField = field({ label: "First address", value: given.start || "700", mono: true });
  const endField = field({ label: "Last address", value: given.end || "7FF", mono: true });
  const timeoutField = field({ label: "Wait per address (ms)", mono: true,
    value: String(given.timeout_ms || 100), type: "number" });
  const genericBox = checkbox({ label: "Engine codes and self-tests (OBD-II)",
    checked: given.generic ?? true });
  const udsBox = checkbox({ label: "Every module (UDS)", checked: given.uds ?? true });
  const formatBoxes = FORMATS.map((format) => checkbox({ label: format.toUpperCase(),
    checked: given.formats?.includes(format) ?? true, flush: true }));
  // Settings of the last report must not work unseen.
  const special = (given.start || "700") !== "700" || (given.end || "7FF") !== "7FF"
    || (given.timeout_ms || 100) !== 100 || (making() && Boolean(given.vin))
    || (given.formats?.length ?? FORMATS.length) !== FORMATS.length;
  const progress = progressBar();
  const progressBox = h("div", { hidden: true }, progress);
  const vinField = field({ label: "VIN (optional)", mono: true, value: (making() && given.vin) || "",
    placeholder: "Read from the car if empty" });
  const generateNote = h("div");
  const generateButton = h("button.btn.btn--primary", { type: "button", text: "Make the report",
    onClick: () => generate() });
  const cancelButton = h("button.btn.btn--danger", { type: "button", text: "Cancel", disabled: true,
    onClick: cancelScan });

  const waiting = [{ value: "", label: "Loading…" }];
  const sessionField = select({ label: "Saved session", value: "", options: waiting });
  const fromSessionButton = h("button.btn", { type: "button", text: "Make a report from it",
    onClick: fromSession });
  const compareA = select({ label: "Earlier scan", value: "", options: waiting });
  const compareB = select({ label: "Later scan", value: "", options: waiting });
  const compareButton = h("button.btn", { type: "button", id: "compare-run", text: "Compare",
    onClick: compare });
  const compareHolder = h("div.stack", { id: "compare-result" });
  const listHolder = h("div");
  const previewHolder = h("div", null, emptyState({ icon: "file", title: "No report open",
    hint: "Make a report, or press Open next to one in the list." }));

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Reports" }),
      h("div.sub", { text: "A document with everything that was read, to keep or to give to your "
        + "mechanic. It contains the car's VIN. Reports stay on this computer." }))),
    card({ title: "New report from the car", body: h("div.stack", null,
      h("div.row", null, busField, genericBox, udsBox, generateButton, cancelButton),
      h("details.module", { open: special }, h("summary", null, h("span",
        { text: "File types, address range, timing and VIN" })),
        h("div.module-body", null, h("div.row", null, formatBoxes),
          h("div.row", null, startField, endField, timeoutField, vinField))),
      progressBox, generateNote) }),
    card({ title: "Report from a saved session (works without the car)",
      body: h("div.row", null, sessionField, fromSessionButton) }),
    card({ title: "Your reports", flush: true, body: listHolder }),
    card({ title: "Report", body: previewHolder }),
    card({ title: "What changed between two scans", body: h("div.stack", null,
      h("div.row", null, compareA, compareB, compareButton), compareHolder) }));

  /* ---------------------------------------------------------------- list */

  async function refreshList() {
    let reports;
    try { ({ reports } = await api.reports()); }
    catch (error) { mount(listHolder, errorState(error, { onRetry: refreshList })); return; }
    const small = (text, onClick) => h("button.btn.btn--sm.btn--ghost",
      { type: "button", text, onClick });
    mount(listHolder, dataTable({
      columns: [
        { label: "Made", render: (row) => dateTimeOf(row.created) },
        { label: "From", render: (row) => (row.source === "live" ? "the car" : "saved session")
          + (row.demo ? " (DEMO)" : "") },
        { label: "VIN", mono: true, render: (row) => row.vehicle?.vin || "—" },
        { label: "Contents", render: totalsText },
        { label: "Complete", render: (row) => (row.aborted ? pill("Partial", "partial")
          : tonePill("Yes", "ok")) },
        { label: "", render: (row) => h("span.row", null,
          h("button.btn.btn--sm", { type: "button", text: "Open", onClick: () => choose(row) }),
          h("button.btn.btn--sm", { type: "button", text: "One page",
            onClick: () => choose(row, true) }),
          ...FORMATS.filter((format) => row.formats.includes(format))
            .map((format) => small(format.toUpperCase(), () => save(row, format))),
          small("ZIP", () => save(row, "zip"))) },
      ],
      rows: reports, emptyTitle: "No reports yet",
        empty: "Make one from the car or from a saved session.",
    }));
  }

  function totalsText(row) {
    const { modules, dtcs, unread_modules: unread } = row.totals || {};
    return [countText(modules ?? 0, "module"),
      dtcs === null || dtcs === undefined ? "codes not read" : countText(dtcs, "code"),
      row.past_codes ? countText(row.past_codes, "past code") : null,
      unread ? `${countText(unread, "module")} not read` : null].filter(Boolean).join(", ");
  }

  /* ------------------------------------------------------------ generate */

  function generate({ vin = control(vinField).value.trim() || null, allowMismatch = false } = {}) {
    const formats = FORMATS.filter((_, index) => control(formatBoxes[index]).checked);
    if (!formats.length) { toast("Choose at least one file type", "warn"); return false; }
    return runReport({
      bus: control(busField).value, start: control(startField).value, end: control(endField).value,
      timeout_ms: Number(control(timeoutField).value) || 100,
      generic: control(genericBox).checked, uds: control(udsBox).checked, formats,
      vin, allow_vin_mismatch: allowMismatch,
    });
  }

  let shown;                   // redrawn only when it changed: it can have buttons
  function renderMaking() {
    generateButton.disabled = making();
    cancelButton.disabled = !making();
    progressBox.hidden = !making();
    if (making()) progress.update(scans.running.fraction);
    const now = making() ? "making" : scans.report;
    if (now === shown) return;
    shown = now;
    if (making()) {
      mount(generateNote, loadingState("Reading the car. This can take several minutes. You can "
        + "use the other screens meanwhile."));
    } else mount(generateNote, scans.report ? outcome(scans.report) : null);
  }

  function outcome({ at, meta, error, dismissed }) {
    if (dismissed) return null;
    const said = (text) => banner(`${text} (${clockOf(at)})`, "warn");
    if (error?.code === "vin_mismatch") {
      const { entered } = error.detail;
      return vinConflict(error.detail, {
        useCar: () => { if (generate({ vin: null })) control(vinField).value = ""; },
        useTyped: () => generate({ vin: entered, allowMismatch: true }),
      });
    }
    if (error) {
      return h("div.stack", null, h("p.sub", { text: `Tried at ${clockOf(at)}.` }),
        errorState(error, { onRetry: () => generate() }));
    }
    if (!meta) return said("Stopped. No report was made.");
    return meta.aborted ? said(`The report is partial: ${
      plainError(meta.aborted).replace(/\.$/, "")}.`) : null;
  }

  // The user turned to a report: what is said about another one is over.
  function choose(row, onePage = false) {
    if (scans.report && scans.report.meta?.id !== row.id && !making()) {
      scans.report = { ...scans.report, dismissed: true };
      renderMaking();
    }
    preview(row, onePage);
  }

  async function fromSession() {
    const id = control(sessionField).value;
    if (!id) { toast("Choose a session first", "warn"); return; }
    try {
      const meta = await api.reportFromSession({ session_id: Number(id), formats: FORMATS });
      if (!ctx.alive()) return;
      choose(meta);
      refreshList();
    } catch (error) { toast(error.message, "err", 0); }
  }

  // Report documents are addressed by an unguessable id and exempt from the bearer
  // check (a browser cannot attach a header to an iframe navigation). Everything that
  // acts still needs the token; see web/app.py.
  function documentUrl(row, kind) {
    return `/api/reports/${row.id}/${kind === "zip" || kind === "html" ? kind : `download/${kind}`}`;
  }

  function preview(row, onePage = false, { scroll = true } = {}) {
    opening += 1;
    scans.openReport = { id: row.id, onePage };
    const url = documentUrl(row, "html") + (onePage ? "?one_page=1" : "");
    const frame = h("iframe", { title: onePage ? "One-page summary" : "Report",
      class: "report-frame", src: url });
    const notes = onePage ? notesForm(row) : null;
    const textMissing = () => {
      if (!notes?.unsaved()) return false;
      toast("Press Put on the page first, or your text is missing", "warn");
      return true;
    };
    const choice = (text, one) => h("button.btn.btn--sm", { type: "button", text,
      "aria-pressed": String(one === onePage), onClick: () => preview(row, one) });
    mount(previewHolder, h("div.stack", null,
      h("div.row", null, choice("Full report", false), choice("One page for a mechanic", true)),
      notes?.node,
      h("div.row", null, row.aborted ? pill("Partial", "partial") : null,
        h("button.btn.btn--sm", { type: "button", text: "Print or save as PDF", onClick: () => {
          if (textMissing()) return;
          try { frame.contentWindow.focus(); frame.contentWindow.print(); }
          catch (error) { toast(`Could not print: ${error.message}`, "warn"); }
        } }),
        h("a.btn.btn--sm.btn--ghost", { href: url, target: "_blank",
          onClick: (event) => { if (textMissing()) event.preventDefault(); },
          rel: "noopener",
          text: "Open in a new tab" })), frame));
    if (scroll) previewHolder.scrollIntoView({ block: "nearest" });
  }

  // What only the owner knows. It is kept with this report until the server stops.
  function notesForm(row) {
    const saved = { complaint: "", odometer: "", ...row.notes };
    const typed = drafts.get(row.id) || saved;
    const complaint = field({ label: "What do you notice? (optional)", value: typed.complaint,
      placeholder: "e.g. Shakes when cold, since last week" });
    const odometer = field({ label: "Odometer (optional)", value: typed.odometer,
      placeholder: "e.g. 48,200 miles" });
    control(complaint).maxLength = 300;
    control(odometer).maxLength = 20;
    const now = () => ({ complaint: control(complaint).value, odometer: control(odometer).value });
    for (const node of [complaint, odometer]) {
      control(node).addEventListener("input", () => drafts.set(row.id, now()));
    }
    const button = h("button.btn.btn--sm", { type: "button", text: "Put on the page",
      onClick: async () => {
        button.disabled = true;
        const request = api.reportNotes(row.id, now());
        saving.set(row.id, request);
        try {
          const meta = await request;
          drafts.delete(row.id);
          if (ctx.alive()) { preview(meta, true); refreshList(); }
        } catch (error) { toast(plainError(error), "err", 0); button.disabled = false; }
        finally { if (saving.get(row.id) === request) saving.delete(row.id); }
      } });
    return {
      node: h("div.stack", null, h("div.grid.grid--form", null, complaint, odometer),
        h("div.row", null, button)),
      unsaved: () => Object.entries(now()).some(([key, text]) => text !== saved[key]),
    };
  }

  let opening = 0;             // the newest report asked for; a slower one must not win

  // From a repair (#/reports?one_page=<report ID>), or the one that was open before.
  async function openById({ id, onePage }, { asked = false } = {}) {
    const mine = (opening += 1);
    try {
      await saving.get(id)?.catch(() => {});      // its own message says so if it failed
      const meta = await api.reportMeta(id);
      if (ctx.alive() && mine === opening) preview(meta, onePage, { scroll: asked });
    } catch (error) {
      if (!ctx.alive() || mine !== opening) return;
      // The server keeps the newest 50, until it stops.
      if (!asked && error.code === "report_not_found") scans.openReport = null;
      else mount(previewHolder, errorState(error));
    }
  }

  async function save(row, kind) {
    // Through fetch, so a failure is a message instead of a file holding an error.
    try {
      const response = await rawResponse(documentUrl(row, kind));
      downloadBlob(`pacifica-${row.demo ? "DEMO-" : ""}report-${row.id}.${kind}`,
        await response.blob());
    } catch (error) { toast(error.message, "err", 0); }
  }

  /* ------------------------------------------------------------- compare */

  async function loadSessions({ restore = false } = {}) {
    let rows = [];
    try { ({ rows } = await api.dbTable("sessions", { limit: 200, order: "id", dir: "desc" })); }
    catch { /* the pickers say there is nothing to choose */ }
    // Only a session that read the modules' codes can say a code is gone; the engine's own
    // list cannot be compared with a scan of the modules.
    const readable = rows.filter((row) => row.read_module_codes ?? row.read_codes
      ?? /^(check|dtc-all|capture|dump|scan)$/.test(row.command));
    const fill = (node, list, chosen) => {
      mount(control(node), h("option", { value: "", text: list.length ? "Choose…"
        : "None saved yet" }),
        list.map((row) => h("option", { value: row.id, text: sessionLabel(row) })));
      control(node).value = String(chosen ?? "");
    };
    fill(sessionField, rows, null);
    const comparable = readable.length > 1;
    fill(compareA, readable, comparable ? readable[1].id : null);
    fill(compareB, readable, comparable ? readable[0].id : null);
    compareButton.disabled = !comparable;
    mount(compareHolder, comparable ? null
      : h("p.sub", { text: "Needs two saved sessions in which trouble codes were read." }));
    if (restore && compared && [compared.a, compared.b]
      .every((id) => readable.some((row) => String(row.id) === id))) {
      control(compareA).value = compared.a;
      control(compareB).value = compared.b;
      renderDiff(compared.diff);
    }
  }

  let nameOf = (_bus, id) => id;
  const naming = moduleNamer().then((lookup) => { nameOf = lookup; })
    .catch(() => {});

  async function compare() {
    const a = control(compareA).value;
    const b = control(compareB).value;
    if (!a || !b || a === b) { toast("Choose two different sessions", "warn"); return; }
    mount(compareHolder, loadingState("Comparing…"));
    try {
      const diff = await api.reportCompare(Number(a), Number(b));
      compared = { a, b, diff };
      if (ctx.alive()) renderDiff(diff);
    } catch (error) { mount(compareHolder, errorState(error, { onRetry: compare })); }
  }

  function renderDiff(diff) {
    if (diff.comparable === false) {
      mount(compareHolder, banner(`These two cannot be compared: ${diff.reason}`, "warn"));
      return;
    }
    const { appeared, cleared, changed: moved = [], unchanged } = diff.dtcs;
    const section = (title, rows) => (rows.length ? h("div", null, h("h3", { text: title }),
      dataTable({
      columns: [
        { label: "Module", render: (row) => (row.module ? nameOf(row.bus, row.module) : "—") },
        { label: "Code", mono: true, render: (row) => [row.code, row.failure_type]
          .filter(Boolean).join("-") },
        { label: "Meaning", render: (row) => row.description || "—" },
        { label: "State", render: (row) => (row.before ? `${stateText(row.before)}, now `
          + stateText(row.after) : stateText(row.state)) }],
      rows })) : null);
    const day = (side) => whenOf(side?.started_at || side?.generated_at);
    const changed = diff.identification_changed || [];
    mount(compareHolder,
      h("p", { text: `From ${day(diff.a)} to ${day(diff.b)}.` }),
      diff.demo ? banner("DEMO: both scans are of a made-up car.", "demo") : null,
      diff.reason ? banner(diff.reason, "warn") : null,
      h("div.row", null,
        tonePill(`${appeared.length} new`, appeared.length ? "warn" : "ok"),
        tonePill(`${cleared.length} gone`, "idle"), moved.length
          ? tonePill(`${moved.length} in another state`, "info") : null,
        tonePill(`${unchanged} the same`, "idle")),
      section("New codes", appeared), section("Codes that are gone", cleared),
      section("Codes whose state changed", moved),
      changed.length ? h("div", null, h("h3", { text: "Module identity that changed" }), dataTable({
        columns: [{ label: "Module", render: (row) => nameOf(row.bus, row.module) },
          { label: "What", render: (row) => didLabel(row.did) },
          { key: "before", label: "Before" }, { key: "after", label: "After" }],
        rows: changed })) : null);
  }

  let running = making();
  const unsubscribe = subscribe((what) => {
    renderMaking();
    if (what === "progress") return;
    if (running && !making() && scans.report?.meta) {
      preview(scans.report.meta);
      refreshList();
      loadSessions();
    }
    running = making();
  });
  renderMaking();
  refreshList();
  naming.then(() => loadSessions({ restore: true }));
  const asked = ctx.params.get("one_page");
  if (asked) openById({ id: asked, onePage: true }, { asked: true });
  else if (scans.openReport) openById(scans.openReport);
  return { dispose: unsubscribe };
}
