// Repairs (#/repairs, #/repairs?id=3): scan the car, do the work, scan again, and see
// what changed. The scans run in scans.js, so leaving the screen does not stop them.
//
// Codes can be cleared here, as one optional step. The page never sends it by itself
// and never offers to send it twice: after an unclear answer only a new scan can tell.

import { clear, h, mount } from "../dom.js";
import { api } from "../api.js";
import {
  banner, card, confirmDialog, dataTable, dtcList, emptyState, errorState, field, keyValues,
  loadingState, progressBar, select, stateText, toast, tonePill, verdict,
} from "../components.js";
import { dateTimeOf, plainError, sessionLabel, valueText, whenOf } from "../format.js";
import { confirmSend } from "../outcome.js";
import { navigate } from "../router.js";
import { blockedByScan, cancelScan, forgetResults, runRepairScan, scans,
         subscribe } from "../scans.js";
import { moduleNamer, pidLabel } from "../vehicle.js";

const STAGE = { needs_before: ["First scan missing", "warn"], working: ["In progress", "info"],
  checked: ["Checked", "info"], closed: ["Closed", "idle"] };
const GROUPS = [
  ["still_there", "Still there"], ["new", "New since the repair started"],
  ["cant_tell", "Cannot tell"], ["not_active", "Not active now, remembered as a past fault"],
  ["gone", "Gone (not proof of a repair)"],
];
const CLEARED = {
  ok: ["info", "The car confirmed that it cleared its engine codes."],
  refused: ["err", "The car refused. No codes were cleared."],
  unknown: ["warn", "It is not known whether the codes were cleared. Do not send it again. "
    + "Check the result: the new scan shows what is there now."],
};

const MISSING = { not_reported: "Not reported", not_read: "Not read",
  not_tested: "Not tested yet" };
const stateOf = (row, side) => (row[side] ? stateText(row[side]) : MISSING[row[`${side}_missing`]]);
const control = (node) => node.querySelector("select, input");
const head = (title, sub, extra = null) => h("div.view__head", null,
  h("div", null, h("h1", { text: title }), h("div.sub", { text: sub })), extra);
const stagePill = (stage) => tonePill(...(STAGE[stage] || [stage, "idle"]));

export function render(root, ctx) {
  const id = Number(ctx.params.get("id"));
  return id ? oneRepair(root, ctx, id) : allRepairs(root, ctx);
}

/* -------------------------------------------------------------------- list */

function allRepairs(root, ctx) {
  const title = field({ label: "What are you repairing?", placeholder: "e.g. Front left wheel sensor" });
  control(title).maxLength = 120;
  const first = select({ label: "First scan", value: "",
    options: [{ value: "", label: "Scan the car now (recommended)" }] });
  const button = h("button.btn.btn--primary", { type: "button", text: "Start the repair",
    onClick: start });
  const problem = h("div");
  const list = h("div", null, loadingState("Loading repairs…", { panel: true }));
  mount(root,
    head("Repairs", "Scan the car before and after a repair, and see what changed."),
    card({ title: "Start a repair", body: h("div.stack", null,
      h("div.grid.grid--form", null, title, first), h("div.row", null, button),
      h("p.sub", { text: "The first scan reads every module and saves what it finds. It takes a "
        + "few minutes, with the ignition on. It changes nothing in the car." }), problem) }),
    card({ title: "Your repairs", flush: true, body: list }));

  async function start() {
    const name = control(title).value.trim();
    if (!name) { toast("Give the repair a name first", "warn"); control(title).focus(); return; }
    const earlier = control(first).value;
    if (!earlier && blockedByScan()) return;
    button.disabled = true;
    try {
      const repair = await api.startRepair({ title: name,
        session_id: earlier ? Number(earlier) : null });
      if (!earlier) runRepairScan(repair.id, "before");
      if (ctx.alive()) navigate("/repairs", { id: repair.id });
    } catch (error) { mount(problem, errorState(error)); button.disabled = false; }
  }

  async function load() {
    try {
      const { available, repairs } = await api.repairs();
      if (!ctx.alive()) return;
      button.disabled = !available;
      mount(list, available ? dataTable({
        columns: [{ key: "title", label: "Repair" },
          { label: "Started", render: (row) => whenOf(row.created_at) },
          { label: "State", render: (row) => stagePill(row.stage) }],
        rows: repairs, rowLabel: "Open repair", emptyTitle: "No repairs yet",
        empty: "Start one above before you change anything on the car.",
        onRowClick: (row) => navigate("/repairs", { id: row.id }) })
        : emptyState({ icon: "database", title: "Repairs need the saved history",
          hint: "Saving is switched off. Start the server without --no-log." }));
    } catch (error) { if (ctx.alive()) mount(list, errorState(error, { onRetry: load })); }
  }

  // For someone who thought of this after a scan: only one that read the modules' codes.
  async function loadScans() {
    try {
      const { rows } = await api.dbTable("sessions", { limit: 100, order: "id", dir: "desc" });
      control(first).append(...rows.filter((row) => row.read_module_codes)
        .map((row) => h("option", { value: row.id, text: `Use: ${sessionLabel(row)}` })));
    } catch { /* scanning now is still offered */ }
  }
  load();
  loadScans();
  return {};
}

/* -------------------------------------------------------------- one repair */

function oneRepair(root, ctx, id) {
  let repair = null;
  let nameOf = (_bus, module) => `Module ${module}`;
  let preview = null;           // the clear that was reviewed, until it is used or dropped
  let clearing = false;
  let elsewhere = false;        // a repair scan that this page did not start (or was reloaded)
  let message = null;           // what the last attempt to clear reported
  const progress = progressBar();
  const progressText = h("p.sub");
  const progressBox = h("div.stack", { hidden: true }, progress, progressText,
    h("div.row", null, h("button.btn.btn--danger", { type: "button", text: "Cancel",
      onClick: cancelScan })));
  const body = h("div.stack");
  mount(root, loadingState("Loading the repair…", { panel: true }));

  const last = (kind) => [...repair.steps].reverse().find((step) => step.kind === kind);
  const scanning = () => scans.running?.kind === "repair" && scans.running.repair === id;
  const day = (step) => dateTimeOf(step.kind === "clear" ? step.ts : step.read_at);

  async function load() {
    try {
      repair = await api.repair(id);
      if (ctx.alive()) show();
    } catch (error) {
      if (ctx.alive()) mount(root, head("Repair", ""), errorState(error, { onRetry: load }));
    }
  }

  function show() {
    const closed = Boolean(repair.closed_at);
    mount(root,
      head(repair.title, `Started ${dateTimeOf(repair.created_at)}`
        + `${repair.vin ? `, VIN ${repair.vin}` : ""}`,
      h("div.row", null, stagePill(repair.stage),
        last("before") ? h("button.btn.btn--sm", { type: "button", text: "One page for a mechanic",
          onClick: summary }) : null,
        h("a.btn.btn--sm.btn--ghost", { href: "#/repairs", text: "All repairs" }),
        h("button.btn.btn--sm", { type: "button", text: closed ? "Open again" : "Close repair",
          onClick: () => (closed ? setClosed(false) : askClose()) }))),
      progressBox, body);
    renderSteps();
    showProgress();
  }

  async function summary() {
    try {
      const meta = await api.repairSummary(id);
      if (ctx.alive()) navigate("/reports", { one_page: meta.id });
    } catch (error) { toast(plainError(error), "err", 0); }
  }

  function showProgress() {
    progressBox.hidden = !scanning();
    if (!scanning()) return;
    progress.update(scans.running.fraction);
    progressText.textContent = scans.running.text;
  }

  function askClose() {
    const { result, stage } = repair;
    const unsure = stage !== "checked" ? "The result has not been checked since the work was done. "
      : result?.counts?.still_there || result?.counts?.new ? "There are still codes. " : "";
    if (!unsure) { setClosed(true); return; }
    confirmDialog({ title: "Close this repair?", confirmLabel: "Close repair",
      text: `${unsure}You can open it again later.`, onConfirm: () => setClosed(true) });
  }

  async function setClosed(closed) {
    if (closed && scanning()) { toast("Wait for the scan, or cancel it first", "warn"); return; }
    try {
      repair = await (closed ? api.closeRepair(id) : api.reopenRepair(id));
      preview = null;
      if (ctx.alive()) show();
    } catch (error) { toast(plainError(error), "err", 0); }
  }

  function scanButton(kind, text, primary) {
    return h(`button.btn${primary ? ".btn--primary" : ""}`, { type: "button", text,
      disabled: scanning() || elsewhere || clearing, onClick: () => {
        preview = message = null;
        runRepairScan(id, kind);
      } });
  }

  function renderSteps() {
    const before = last("before");
    const after = last("after");
    const open = !repair.closed_at;
    const failure = scans.repair?.id === id ? scans.repair : null;
    mount(body,
      elsewhere ? banner("A repair scan is already running. This page updates when it ends.",
        "info") : null,
      failure?.error ? banner(plainError(failure.error), "err") : null,
      failure && !failure.error && !failure.added ? banner(failure.cancelled
        ? "The scan was stopped before any module was read. Nothing was added to this repair."
        : "No module answered. Turn the ignition on and scan again.", "warn") : null,
      after ? resultCard() : null,
      card({ title: "1. Before the repair", actions: open && !after && !clears().length
        ? scanButton("before", before ? "Scan again" : "Scan the car", !before) : null,
      body: before ? scanFacts(before) : h("p.sub", { text: "Turn the ignition on and scan the "
        + "car before you change anything." }) }),
      before ? card({ title: "2. Do the work", body: h("div.stack", null,
        h("p", { text: "Take the time you need. This repair stays here, also when you close the "
          + "app." }), clearSection(before, open)) }) : null,
      before ? card({ title: "3. Check the result", actions: open
        ? scanButton("after", after ? "Check again" : "Check the result", true) : null,
      body: after ? scanFacts(after) : h("p.sub", { text: "When the work is done, turn the "
        + "ignition on. The same modules are read again and compared with the first scan." }) })
        : null);
  }

  const clears = () => repair.steps.filter((step) => step.kind === "clear"
    && step.detail.status !== "not_sent");

  function scanFacts(step) {
    const { complete, earlier, vins, freeze } = step.detail;
    return h("div.stack", null,
      complete ? null : banner("This scan did not finish, so some modules are missing.", "warn"),
      step.detail.whole ? null : banner("This scan covers only a part of the car. The next one asks "
        + "the same modules.", "info"),
      vins?.length ? null : banner("The car did not say which one it is.", "warn"),
      h("p", { text: `Read ${day(step)}${earlier ? ", before this repair was started" : ""}.` }),
      freeze?.dtc ? freezeDetails(freeze) : null,
      h("div.row", null, h("a.btn.btn--sm.btn--ghost", {
        href: `#/db?table=dtcs&session_id=${step.session_id}`, text: "See the saved codes" })));
  }

  function freezeDetails(freeze) {
    return h("details.module", null,
      h("summary", null, h("span", { text: `Freeze frame saved with ${freeze.dtc}` })),
      h("div.module-body", null, keyValues((freeze.params || []).map((row) =>
        [row.name, `${valueText(row.value)} ${row.unit}`]))));
  }

  /* ------------------------------------------------------------- result */

  function resultCard() {
    const { result } = repair;
    if (!result) return null;
    const rows = (name) => result.rows.filter((row) => row.category === name);
    const table = ([name, title]) => (rows(name).length ? h("div", null, h("h3", { text: title }),
      dataTable({ rows: rows(name), columns: [
        { label: "Module", render: (row) => (row.bus === "obd" ? "Engine"
          : nameOf(row.bus, row.module)) },
        { label: "Code", mono: true, render: (row) => [row.code, row.failure_type]
          .filter(Boolean).join("-") },
        { label: "What it means", render: (row) => [row.description
          || "No description for this code", row.note].filter(Boolean).join(". ") },
        { label: "Before", render: (row) => stateOf(row, "before") },
        { label: "Now", render: (row) => stateOf(row, "after") }] })) : null);
    const missing = result.not_compared.map((row) => nameOf(row.bus, row.module)).join(", ");
    return card({ title: "Result", body: h("div.stack", null,
      result.outdated ? banner("Codes were cleared after this check. Check the result again.",
        "warn") : null,
      verdict({ kind: result.tone, word: result.headline,
        eyebrow: result.outdated ? "Earlier result, no longer current" : null,
        steps: result.outdated ? ["Check the result again."] : result.next_steps,
        reasons: result.warnings, meta: `Compares ${day(last("before"))} with `
          + `${day(last("after"))}.` }),
      missing ? banner(`Not compared, because it was read in only one scan or in none: ${missing}.`,
        "warn") : null,
      GROUPS.map(table),
      result.unfinished.length ? h("div", null, h("h3", { text: "Self-tests not finished yet" }),
        h("div.row", null, result.unfinished.map((name) => tonePill(pidLabel(name), "warn"))))
        : null) });
  }

  /* -------------------------------------------------------------- clearing */

  function clearSection(before, open) {
    const done = clears();
    const writes = ctx.status?.health?.read_only === false;
    const intro = "Optional: clear the engine codes when the work is done. You can also leave them; "
      + "many go away by themselves after some driving. Codes of the brakes, airbags and body "
      + "modules cannot be cleared here.";
    const button = h("button.btn", { type: "button", text: "Review the codes to clear",
      disabled: clearing || scanning() || elsewhere, onClick: review });
    return h("details.module", { open: Boolean(preview || message || clearing || done.length) },
      h("summary", null, h("span", { text: "Clear the engine codes" }),
        done.length ? tonePill("Requested", "info") : null),
      h("div.module-body", null, h("div.stack", null,
        done.map((step) => h("p", { text: `${day(step)}: ${(CLEARED[step.detail.status]
          || CLEARED.unknown)[1]}${step.detail.reason ? ` ${step.detail.reason}` : ""}` })),
        message,
        clearing ? loadingState("Talking to the car…") : null,
        !open ? null : !repair.may_clear_again ? h("p.sub", { text: "To clear again, the engine has "
          + "to be read first: scan the car." }) : !writes ? h("p.sub", { text: `${intro} This server is read-only. Start it `
          + "with --allow-writes to clear codes." })
          : preview ? previewCard() : h("div.stack", null, h("p.sub", { text: intro }),
            h("div.row", null, button)))));
  }

  async function review() {
    if (blockedByScan()) return;
    clearing = true;
    message = null;
    renderSteps();
    try { preview = await api.clearCodesPreview({ repair_id: id }); }
    catch (error) { message = banner(plainError(error), "warn"); }
    clearing = false;
    if (ctx.alive()) renderSteps();
  }

  function previewCard() {
    const { codes, freeze } = preview;
    const found = ["stored", "pending", "permanent"].flatMap((kind) => (codes[kind] || [])
      .map((dtc) => ({ ...dtc, state: kind })));
    const shown = preview;
    return h("div.stack", null, h("h3", { text: "This is what would be erased" }), dtcList(found),
      (codes.permanent || []).length ? h("p.sub", { text: "A permanent code stays until the car "
        + "has tested that part again." }) : null,
      freeze?.dtc ? freezeDetails(freeze) : null, banner(preview.warning, "warn"),
      h("p.sub", { text: "A copy of these codes is saved with this repair first." }),
      confirmSend(ctx, { ...preview, module: preview.acknowledgement }, {
        title: "Clear the engine codes?", warning: preview.warning, seconds: 120,
        hint: `Type ${preview.acknowledgement} to erase the codes listed on the page.`,
        onSend: () => send(shown) }));
  }

  async function send(shown) {
    preview = null;
    message = null;
    clearing = true;
    renderSteps();
    try {
      const answer = await api.clearCodesConfirm({ confirm_token: shown.confirm_token,
        acknowledgement: shown.acknowledgement });
      repair = answer.repair;
    } catch (error) {
      // The stored step, read again below, says whether anything was sent.
      message = banner(plainError(error), "err");
      try { repair = await api.repair(id); } catch { /* the message above stays */ }
    }
    clearing = false;
    if (clears().length) forgetResults();
    if (ctx.alive()) show();
  }

  let running = scanning();
  const unsubscribe = subscribe((what) => {
    if (what === "progress") { showProgress(); return; }
    if (running && !scanning()) load();
    else if (repair) { showProgress(); if (running !== scanning()) renderSteps(); }
    running = scanning();
  });
  const watch = setInterval(() => {
    const now = ctx.status?.status?.job?.holder === "repair-scan"
      && scans.running?.kind !== "repair";
    if (now === elsewhere) return;
    elsewhere = now;
    if (elsewhere && repair) renderSteps();
    else load();
  }, 1000);
  clear(body);
  load();
  moduleNamer().then((lookup) => { nameOf = lookup; if (ctx.alive() && repair) renderSteps(); })
    .catch(() => {});
  return { dispose() { clearInterval(watch); unsubscribe(); } };
}
