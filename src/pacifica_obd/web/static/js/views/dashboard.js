// Dashboard (#/): is the car all right? One check of every module with a verdict,
// the engine's own codes in words, the connection and the latest sessions.

import { h, clear, mount } from "../dom.js";
import { api } from "../api.js";
import { navigate } from "../router.js";
import {
  card, cardBody, kpi, pill, emptyState, errorState, toast, dataTable, dtcList, isCounted,
  verdict, verdictLevel, loadingState, keyValues, progressBar, tonePill,
} from "../components.js";
import { commandText, dateTimeOf, readText, unitText, valueText } from "../format.js";
import { createTask, scanFraction } from "../jobs.js";
import { busLabel, lastPretrip, moduleNamer, pidLabel, powertrainOf, powertrainText } from "../vehicle.js";

const CODE_KINDS = [["stored", "Stored"], ["pending", "Not confirmed yet"],
  ["permanent", "Permanent"]];

// Kept while the page is open, so coming back to the dashboard does not lose a check
// that took minutes. It is always shown with the time it was made.
let lastCheck = null;     // {at, verdict, scan, readiness, problems}
let engine = null;        // the last /api/obd/dtc answer
let freeze = null;

export function render(root, ctx) {
  let nameOf = (bus, id) => `Module ${id}`;
  let wasAttached = false;

  const checkButton = h("button.btn.btn--primary", { type: "button", id: "check-run",
    text: "Check the car", onClick: runCheck });
  const cancelButton = h("button.btn.btn--danger", { type: "button", id: "check-cancel",
    text: "Cancel", hidden: true, onClick: () => task.cancel() });
  const progress = progressBar();
  const progressText = h("p.sub", { role: "status" });
  const progressBox = h("div.stack", { hidden: true }, progress, progressText);
  const checkBody = h("div.stack");
  const kpis = h("div.grid.grid--kpi");
  const engineBody = h("div.stack");
  const connection = h("div");

  const checkCard = card({ title: "Pre-trip check", actions: [cancelButton, checkButton],
    body: h("div.stack", null, progressBox, checkBody) });
  const engineCard = card({ title: "Engine codes", body: engineBody,
    actions: h("button.btn.btn--sm", { type: "button", text: "Read again",
      onClick: () => readEngine() }) });
  const connectionCard = card({ title: "Connection", body: connection,
    actions: h("a.btn.btn--sm.btn--ghost", { href: "#/settings", text: "Settings" }) });
  const sessionsCard = card({ title: "Recent sessions", flush: true,
    body: loadingState("Loading recent sessions…", { panel: true }),
    actions: h("a.btn.btn--sm.btn--ghost", { href: "#/db", text: "Open database" }) });

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Dashboard" }),
      h("div.sub", { text: "The state of your car at a glance." }))),
    checkCard, kpis, h("div.grid.grid--2", null, engineCard, connectionCard), sessionsCard);

  /* --------------------------------------------------------------- check */

  let step = { base: 0, share: 0 };
  const task = createTask(ctx, {
    onProgress(event) {
      const inside = scanFraction(event, { buses: ["can-c", "can-ihs"] });
      if (inside !== null) progress.update(step.base + inside * step.share);
      if (event.request_id && event.bus) {
        progressText.textContent = `Asking the car's modules (${busLabel(event.bus)}, `
          + `${event.request_id})…`;
      }
    },
  });

  async function runCheck() {
    if (task.running) return;
    task.begin();
    const problems = [];
    const part = async (text, base, share, name, call) => {
      if (task.cancelled) return null;
      step = { base, share };
      progress.update(base);
      progressText.textContent = text;
      try {
        return await task.step(name, call);
      } catch (error) {
        problems.push(`${text.replace("…", "")}: ${error.message}`);
        return null;
      }
    };
    checkButton.hidden = true;
    cancelButton.hidden = false;
    progressBox.hidden = false;
    clear(checkBody);
    try {
      const generic = await part("Reading the engine codes…", 0, 0.05, "obd-dtc", api.obdDtc);
      const readiness = await part("Reading the emissions self-tests…", 0.05, 0.05, "obd-readiness",
        api.obdReadiness);
      const scan = await part("Asking the car's modules…", 0.1, 0.9, "uds-dtc-all",
        () => api.udsDtcAll({ bus: "both", start: "700", end: "7FF", timeout_ms: 100 }));
      if (!ctx.alive()) return;
      // The code scan searches for the modules itself, so its list is the discovery.
      const checks = { discovery: scan, dtcs: scan, generic, readiness };
      const result = await api.pretripVerdict(checks);
      if (!ctx.alive()) return;
      if (generic) { engine = generic; freeze = null; }
      lastPretrip.checks = checks;
      lastCheck = { at: new Date().toISOString(), verdict: result, scan, readiness, problems };
      renderCheck();
    } catch (error) {
      if (ctx.alive()) mount(checkBody, errorState(error, { onRetry: runCheck }));
    } finally {
      task.end();
      checkButton.hidden = false;
      cancelButton.hidden = true;
      progressBox.hidden = true;
      if (ctx.alive()) { renderKpis(); renderEngine(); loadSessions(); }
    }
  }

  function renderCheck() {
    if (!lastCheck) {
      mount(checkBody,
        h("p.sub", { text: "Reads the trouble codes of every module in the car and the "
        + "engine's self-tests, then says whether anything needs attention. It only reads; nothing "
        + "is cleared or changed. It can take a few minutes." }));
      return;
    }
    const { at, verdict: result, scan, readiness, problems } = lastCheck;
    const [kind, word] = verdictLevel(result.level);
    const missing = result.missing || [];
    const reasons = result.reasons?.length ? result.reasons
      : result.level === "READY" ? ["Every module answered and none has a trouble code."] : [];
    const list = (title, lines) => (lines.length ? h("div", null, h("h3", { text: title }),
      h("ul", null, lines.map((text) => h("li", { text })))) : null);
    mount(checkBody,
      verdict({ kind, word, reasons,
        meta: `Checked ${dateTimeOf(at)}. This reads trouble codes. It cannot see tyres, brake `
          + `wear or leaks.` }),
      list("Could not be checked", [...missing, ...problems]),
      codesByModule(scan),
      readiness?.monitors?.length ? h("details.module", null,
        h("summary", null, h("span", { text: "Emissions self-tests (readiness monitors)" })),
        h("div.module-body", null, h("div.row", null, readiness.monitors.map((monitor) =>
          tonePill(`${pidLabel(monitor.name)}: ${monitor.complete ? "done" : "not finished"}`,
            monitor.complete ? "ok" : "warn"))))) : null);
  }

  function codesByModule(scan) {
    const faulty = (scan?.modules || []).filter((m) => m.status === "ok"
      && (m.dtcs || []).some(isCounted));
    if (!faulty.length) return null;
    return h("div", null, h("h3", { text: "Codes by module" }), faulty.map((m) =>
      h("details.module", null,
        h("summary", null, h("span", { text: nameOf(m.bus, m.request_id) }),
          h("span.sub.mono", { text: m.request_id }),
          tonePill(countText(m.dtcs.filter(isCounted).length), "warn")),
        h("div.module-body", null, dtcList(m.dtcs)))));
  }

  /* --------------------------------------------------------------- tiles */

  const countText = (count) => `${count} code${count === 1 ? "" : "s"}`;

  function renderKpis() {
    const adapter = ctx.status?.health?.adapter || {};
    const scan = lastCheck?.scan;
    const answered = (scan?.modules || []).filter((m) => m.status === "ok").length;
    const total = scan?.modules?.length || 0;
    const power = powertrainText(powertrainOf(scan) || adapter.powertrain);
    const note = (text) => h("span.sub", { text });
    mount(kpis,
      kpi({ label: "12 V battery", value: adapter.attached ? adapter.voltage?.value : null,
        unit: unitText(adapter.voltage?.unit) || "V", foot: note("measured at the adapter") }),
      kpi({ label: "Engine codes", value: engine?.total ?? null,
        foot: note(engine?.total ? "see below" : "from the engine computer") }),
      kpi({ label: "Codes in all modules", value: scan?.total_dtcs ?? null,
        emptyText: "Not checked",
        foot: note(scan ? `${answered} of ${total} modules read` : "run the check") }),
      kpi({ label: "Modules found", value: scan ? total : null, emptyText: "Not checked",
        foot: h("a", { href: "#/modules", text: "see all modules" }) }),
      kpi({ label: "Drive system", value: power, emptyText: "Not known yet",
        foot: note(power ? "from the modules that answered" : "run the check") }));
  }

  /* -------------------------------------------------------- engine codes */

  async function readEngine() {
    if (task.running) { toast("Wait for the check to finish", "warn"); return; }
    mount(engineBody, loadingState("Reading the engine codes…"));
    try {
      engine = await api.obdDtc();
      freeze = null;
      if (!ctx.alive()) return;
      renderEngine();
      renderKpis();
    } catch (error) {
      if (ctx.alive()) mount(engineBody, errorState(error, { onRetry: readEngine }));
    }
  }

  function renderEngine() {
    if (!engine) {
      mount(engineBody, h("p.sub", { text: "Not read yet. These are the codes behind the "
        + "check-engine light. They are read when the adapter is connected." }));
      return;
    }
    // One row per code: a code can be stored, pending and permanent at the same time.
    const rows = new Map();
    const unread = [];
    for (const [kind, word] of CODE_KINDS) {
      const codes = engine[kind];
      if (!codes) {
        const status = engine.read?.[kind] || "not_read";
        if (kind === "stored" || status !== "not_supported") {
          unread.push(`${word} codes: ${readText(status).toLowerCase()}`);
        }
        continue;
      }
      // Codes that did arrive are shown, but a damaged reply may have lost others.
      if ((engine.read?.[kind] || "ok") !== "ok") {
        unread.push(`${word} codes: the reply was damaged, so there may be more`);
      }
      for (const dtc of codes) if (!rows.has(dtc.code)) rows.set(dtc.code, { ...dtc, state: kind });
    }
    mount(engineBody,
      rows.size ? dtcList([...rows.values()]) : null,
      !rows.size && !unread.length ? emptyState({ icon: "check-circle", title: "No engine codes",
        hint: "The engine computer answered and has no trouble codes." }) : null,
      unread.length ? h("p.sub", { text: `Not fully read. ${unread.join("; ")}.` }) : null,
      engine.stored?.length ? freezeBlock() : null);
  }

  function freezeBlock() {
    if (!freeze) {
      return h("button.btn.btn--sm", { type: "button",
        text: "Show the conditions when it was stored",
        title: "Freeze frame (OBD-II mode 02)", onClick: async (event) => {
          event.currentTarget.disabled = true;
          try { freeze = await api.obdFreeze(); } catch (error) { toast(error.message, "err", 0); }
          if (ctx.alive()) renderEngine();
        } });
    }
    const params = (freeze.params || []).filter((row) => row.value !== null
      && row.value !== undefined);
    if (!params.length) {
      return h("p.sub",
        { text: "The car has no stored conditions (freeze frame) for these codes." });
    }
    const unitOf = (row) => unitText(row.unit ?? row.value?.unit);
    return h("div", null,
      h("h3", { text: `When ${freeze.dtc || "the code"} was stored (freeze frame)` }),
      keyValues(params.map((row) => [pidLabel(row.name),
        `${valueText(row.value?.value ?? row.value)} ${unitOf(row)}`.trim()])));
  }

  /* ---------------------------------------------------------- connection */

  function renderConnection() {
    const adapter = ctx.status?.health?.adapter || {};
    if (!adapter.attached) {
      mount(connection, emptyState({ icon: "plug", title: "Not connected to the car",
        hint: "Plug the adapter into the port under the dashboard and into this computer, turn the "
          + "ignition on, then press Connect.",
        action: h("button.btn.btn--primary", { type: "button", text: "Connect",
          onClick: async (event) => {
          event.currentTarget.disabled = true;
          try { await api.connect({}); } catch (error) { toast(error.message, "err", 0); }
          await ctx.refreshStatus();
          if (ctx.alive()) followStatus(true);
        } }) }));
      return;
    }
    mount(connection, keyValues([
      ["Status", adapter.status || "Connected"], ["Adapter", adapter.adapter || "—"],
      ["Port", adapter.port || "—"], ["Protocol", adapter.protocol || "—"],
      ["Default network", busLabel(ctx.status?.status?.bus || "can-c")],
    ], { sans: true }));
  }

  // The shell polls the status; this only reacts when it changed.
  let seen = null;
  function followStatus(force = false) {
    const adapter = ctx.status?.health?.adapter || {};
    const key = JSON.stringify([adapter, ctx.status?.status?.bus]);
    if (key === seen && !force) return;
    seen = key;
    renderConnection();
    renderKpis();
    const attached = Boolean(adapter.attached);
    // The dashboard never opens the adapter by itself; once it is open, the engine
    // codes are one short read.
    if (attached && !wasAttached && !engine && !task.running) readEngine();
    wasAttached = attached;
  }

  /* ------------------------------------------------------------ sessions */

  async function loadSessions() {
    const holder = cardBody(sessionsCard);
    try {
      const payload = await api.dbTable("sessions", { limit: 5, order: "id", dir: "desc" });
      if (!ctx.alive()) return;
      mount(holder, payload.available === false
        ? emptyState({ icon: "database", title: "Nothing is being saved",
          hint: payload.db_path ? `No database at ${payload.db_path}` : "Saving is switched off." })
        : dataTable({
          columns: [
            { label: "When", render: (row) => dateTimeOf(row.started_at) },
            { label: "What", render: (row) => commandText(row.command) },
            { label: "Result", render: (row) => pill(row.status || "not finished", row.status) },
            { label: "VIN", mono: true, render: (row) => row.vin || "—" },
          ],
          rows: payload.rows, emptyTitle: "No sessions yet",
          empty: "Everything you read from the car is listed here.",
          onRowClick: (row) => navigate("/db", { table: "sessions", highlight: row.id }),
        }));
    } catch (error) {
      if (ctx.alive()) mount(holder, errorState(error, { onRetry: loadSessions }));
    }
  }

  renderCheck();
  renderEngine();
  followStatus(true);
  loadSessions();
  moduleNamer().then((lookup) => { nameOf = lookup; if (ctx.alive() && lastCheck
    && !task.running) renderCheck(); });
  const watch = setInterval(followStatus, 1000);

  return { dispose() { clearInterval(watch); } };
}
