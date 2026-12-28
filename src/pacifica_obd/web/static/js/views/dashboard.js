// Dashboard (#/): is the car all right? One check of every module with a verdict,
// the engine's own codes in words, the connection and the latest sessions.

import { h, clear, mount } from "../dom.js";
import { api } from "../api.js";
import { navigate } from "../router.js";
import {
  banner, card, cardBody, codesLabel, kpi, pill, emptyState, errorState, toast, dataTable, dtcList,
  isCounted, isPast, verdict, verdictLevel, loadingState, keyValues, progressBar, tonePill,
} from "../components.js";
import { clockOf, commandText, countText, dateTimeOf, plainError, readText, unitText,
         valueText } from "../format.js";
import { blockedByScan, cancelScan, engineIsOld, newerThanCheck, readCodes, readEngineCodes,
         runCheck, scans, subscribe } from "../scans.js";
import { busLabel, moduleNamer, pidLabel, powertrainOf, powertrainText } from "../vehicle.js";

const RECONNECTED = "The adapter was reconnected, or the car did not say which one it is, so it is "
  + "not certain that all of this is from the same car. Check the car again.";

const CODE_KINDS = [["stored", "Stored"], ["pending", "Not confirmed yet"],
  ["permanent", "Permanent"]];

// What was read lives in scans.js, so leaving this screen loses neither a check that is
// running nor its result. Everything is shown with the time it was read.

export function render(root, ctx) {
  let nameOf = (bus, id) => `Module ${id}`;
  let wasAttached = false;

  const checkButton = h("button.btn.btn--primary", { type: "button", id: "check-run",
    text: "Check the car", onClick: runCheck });
  const cancelButton = h("button.btn.btn--danger", { type: "button", id: "check-cancel",
    text: "Cancel", hidden: true, onClick: cancelScan });
  const progress = progressBar();
  const progressText = h("p.sub");
  const progressBox = h("div.stack", { hidden: true }, progress, progressText);
  const checkBody = h("div.stack");
  const kpis = h("div.grid.grid--kpi");
  const engineBody = h("div.stack");
  const connection = h("div");
  const repairNote = h("div");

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
    repairNote, checkCard, kpis, h("div.grid.grid--2", null, engineCard, connectionCard), sessionsCard);

  /* --------------------------------------------------------------- check */

  const checking = () => scans.running?.kind === "check";

  function showProgress() {
    if (!checking()) return;
    progress.update(scans.running.fraction);
    progressText.textContent = scans.running.text;
  }

  function renderCheck() {
    checkButton.hidden = checking();
    cancelButton.hidden = !checking();
    progressBox.hidden = !checking();
    if (checking()) { showProgress(); clear(checkBody); return; }
    const failed = scans.checkError
      ? errorState(scans.checkError, { onRetry: runCheck }) : null;
    if (!scans.check) {
      mount(checkBody, failed || h("p.sub", { text: "Reads the trouble codes of every module in "
        + "the car and the engine's self-tests, then says whether anything needs attention. It "
        + "only reads; nothing is cleared or changed. It can take a few minutes." }));
      return;
    }
    const { at, verdict: result, scan, readiness, problems, earlier } = scans.check;
    const newer = newerThanCheck();
    const old = newer.length > 0 || scans.unconfirmed;
    const [kind, word] = verdictLevel(result.level);
    const reasons = result.reasons?.length ? result.reasons
      : result.level === "READY" ? ["Every module answered and none has a trouble code."] : [];
    const list = (title, lines) => (lines.length ? h("div", null, h("h3", { text: title }),
      h("ul", null, lines.map((text) => h("li", { text })))) : null);
    mount(checkBody, failed,
      scans.unconfirmed ? banner(RECONNECTED, "warn") : null,
      newer.map((text) => banner(text, "warn")),
      earlier ? banner(`The check at ${clockOf(earlier.at)} said `
        + `"${verdictLevel(earlier.level)[1]}". This one could not read everything, so what that `
        + "check found still stands.", "warn") : null,
      verdict({ kind: old && kind === "ok" ? "warn" : kind,
        // A newer scan is not a full check, so it takes nothing back: only a good result
        // is put in the past.
        eyebrow: old ? "Earlier result, no longer current" : null,
        word: old && result.level !== "DO_NOT_DRIVE" ? `Was: ${word}` : word, steps: old ? ["Check the car again.",
          ...(result.level === "DO_NOT_DRIVE" ? result.next_steps || [] : [])]
          : result.next_steps || [], reasons,
        meta: `Checked ${dateTimeOf(at)}. This reads trouble codes. It cannot see tyres, brake `
          + `wear or leaks.` }),
      list("Could not be checked", [...result.missing || [], ...problems]),
      codesByModule(scan),
      readiness?.monitors?.length ? h("details.module", null,
        h("summary", null, h("span", { text: "Emissions self-tests (readiness monitors)" })),
        h("div.module-body", null, h("div.row", null, readiness.monitors.map((monitor) =>
          tonePill(`${pidLabel(monitor.name)}: ${monitor.complete ? "done" : "not finished"}`,
            monitor.complete ? "ok" : "warn"))))) : null);
  }

  function codesByModule(scan) {
    const faulty = (scan?.modules || []).filter((m) => m.status === "ok"
      && (m.dtcs || []).some((dtc) => isCounted(dtc) || isPast(dtc)));
    if (!faulty.length) return null;
    return h("div", null, h("h3", { text: "Codes by module" }), faulty.map((m) =>
      h("details.module", null,
        h("summary", null, h("span", { text: nameOf(m.bus, m.request_id) }),
          h("span.sub.mono", { text: m.request_id }),
          tonePill(...codesLabel(m.dtcs))),
        h("div.module-body", null, dtcList(m.dtcs)))));
  }

  /* --------------------------------------------------------------- tiles */

  function renderKpis() {
    const adapter = ctx.status?.health?.adapter || {};
    const { codes, engine } = scans;
    const rows = codes?.rows || [];
    const answered = rows.filter((row) => row.status === "ok").length;
    const found = readCodes(rows);
    const past = found.filter(isPast).length;
    const partial = codes?.last.cancelled || codes?.last.narrow;
    const read = codes ? `read ${clockOf(codes.at)}` : "run the check";
    // The same modules as on Modules & codes, which may be newer than the check above.
    const power = powertrainText(powertrainOf({ modules: rows }) || adapter.powertrain);
    const note = (text) => h("span.sub", { text });
    mount(kpis,
      kpi({ label: "12 V battery", value: adapter.attached ? adapter.voltage?.value : null,
        unit: unitText(adapter.voltage?.unit) || "V", foot: note("measured at the adapter") }),
      kpi({ label: "Engine codes", value: engine?.answer.total ?? null,
        foot: note(engine ? `read ${clockOf(engine.at)}` : "from the engine computer") }),
      kpi({ label: "Codes in all modules", 
        value: answered ? found.filter(isCounted).length : null,
        emptyText: codes ? "Not read" : "Not checked",
        foot: note([past ? `and ${countText(past, "past code")}` : null,
          codes ? `${answered} of ${rows.length} modules read` : null,
          partial ? "last scan incomplete" : null, read].filter(Boolean).join(" · ")) }),
      kpi({ label: "Modules found", value: codes ? rows.length : null, emptyText: "Not checked",
        foot: h("a", { href: "#/modules", text: "see all modules" }) }),
      kpi({ label: "Drive system", value: power, emptyText: "Not known yet",
        foot: note(power ? "from the modules that answered"
          : codes ? "the scan did not show it" : "run the check") }));
  }

  /* -------------------------------------------------------- engine codes */

  async function readEngine() {
    if (blockedByScan()) return;
    mount(engineBody, loadingState("Reading the engine codes…"));
    try {
      await readEngineCodes();     // tells this screen, like every other result
    } catch (error) {
      if (ctx.alive()) mount(engineBody, errorState(error, { onRetry: readEngine }));
    }
  }

  function renderEngine() {
    const engine = scans.engine?.answer;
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
      h("p.sub", { text: `Read at ${clockOf(scans.engine.at)}.` }),
      engine.stored?.length ? freezeBlock() : null);
  }

  function freezeBlock() {
    const { freeze } = scans;
    if (!freeze) {
      return h("button.btn.btn--sm", { type: "button",
        text: "Show the conditions when it was stored",
        title: "Freeze frame (OBD-II mode 02)", onClick: async (event) => {
          event.currentTarget.disabled = true;
          try { scans.freeze = await api.obdFreeze(); }
          catch (error) { toast(plainError(error), "err", 0); }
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
    if (attached && !wasAttached && engineIsOld() && !scans.running) readEngine();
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

  async function loadRepair() {
    try {
      const open = (await api.repairs()).repairs.filter((row) => row.stage !== "closed");
      if (!open.length || !ctx.alive()) return;
      mount(repairNote, banner(open.length === 1 ? `Repair in progress: ${open[0].title}`
        : `${open.length} repairs in progress`, "info", h("a.btn.btn--sm", {
        href: open.length === 1 ? `#/repairs?id=${open[0].id}` : "#/repairs", text: "Open" })));
    } catch { /* the Repairs screen reports it */ }
  }

  let running = Boolean(scans.running);
  const unsubscribe = subscribe((what) => {
    if (what === "progress") { showProgress(); return; }
    renderCheck();
    renderKpis();
    renderEngine();
    if (running && !scans.running) loadSessions();
    running = Boolean(scans.running);
  });
  renderCheck();
  renderEngine();
  followStatus(true);
  loadSessions();
  loadRepair();
  moduleNamer().then((lookup) => { nameOf = lookup; if (ctx.alive()) renderCheck(); });
  const watch = setInterval(followStatus, 1000);

  return { dispose() { clearInterval(watch); unsubscribe(); } };
}
