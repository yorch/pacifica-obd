// The long reads of the car (pre-trip check, module scan, capture, report): the one that
// is running and what the last ones found. They take minutes, so they belong to the page and
// not to a screen: a screen subscribes while it is shown, and finds everything here when it
// comes back.
//
// Results are kept for one car. When the VIN turns out to be another one, what was
// read before is dropped; when it cannot be told, `unconfirmed` says so.

import { api } from "./api.js";
import { announce, codesLabel, isCounted, isPast, toast, verdictLevel } from "./components.js";
import { clockOf, countText, plainError } from "./format.js";
import { createTask, scanFraction } from "./jobs.js";
import { busLabel, lastPretrip } from "./vehicle.js";

// The modules of a scan that had a code, now or in the past.
const withCodes = (scan) => (scan?.modules || []).filter((row) =>
  (row.dtcs || []).some((dtc) => isCounted(dtc) || isPast(dtc))).map((row) => row.request_id);

export const RECONNECTED = "The adapter was reconnected, or the car did not say which one it is, "
  + "so it is not certain that all of this is from the same car. Check the car again.";

const WHOLE_CAR = { bus: "both", start: "700", end: "7FF" };
const NOTHING = { check: null, checkError: null, codes: null, modules: null, identity: null,
  engine: null, freeze: null, partial: false, silent: false, scanError: null,
  unconfirmed: false, capture: null, report: null };

export const scans = {
  ...NOTHING,
  running: null,       // {kind: "check" | "scan" | "repair" | "capture" | "report", text,
                       //  fraction, started, options, repair: its ID}
  repair: null,        // how the last scan of a repair ended: {id, added, cancelled, error}
  log: [],             // the module scan's log: {at, text, status}
  captureLog: [],      // the same for the capture
  openReport: null,    // the report on the Reports screen: {id, onePage}
  // capture:  {at, options, result} or {at, options, error}
  // report:   {at, options, meta} or {at, options, error}; meta is null if it was stopped
  // check:    {at, verdict, scan, readiness, problems, engineKey, earlier}
  // codes:    {at, rows, last}; every row says when it was read
  // modules, identity: {at, bus, rows}; engine: {at, answer}
};

/* --------------------------------------------------------------- listeners */

const listeners = new Set();

// `listener("progress")` while something runs, `listener("change")` for all else.
export function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function tell(what = "change") { for (const listener of [...listeners]) listener(what); }

let refreshStatus = () => {};

/* --------------------------------------------------------- which car it is */

let vins = new Set();       // what this car called itself; a used module can differ
let adapterGone = false;
let mixed = false;          // rows of two scans are in one list without proof it is one car

const ABOUT_THE_CAR = ["check", "codes", "modules", "identity", "engine", "capture"];

function forget(before = Infinity) {
  const old = (item) => item && item.at < before;
  for (const name of [...ABOUT_THE_CAR, "report"]) {
    if (old(scans[name])) scans[name] = null;
  }
  if (scans.codes) scans.codes.rows = scans.codes.rows.filter((row) => row.at >= before);
  if (scans.check?.earlier && scans.check.earlier.at < before) scans.check.earlier = null;
  if (!scans.engine) scans.freeze = null;
  if (!scans.check) lastPretrip.checks = null;
  for (const name of ["log", "captureLog"]) {
    scans[name] = scans[name].filter((line) => line.at >= before);
  }
  if (before === Infinity) Object.assign(scans, NOTHING);
  mixed = false;
  scans.unconfirmed = false;
}

// `since` is when the read that found these VINs began: its own results stay.
function learnVins(found, since) {
  const seen = found.filter((vin) => /^[A-HJ-NPR-Z0-9]{17}$/i.test(vin || ""))
    .map((vin) => vin.toUpperCase());
  if (!seen.length) return;
  if (vins.size && !seen.some((vin) => vins.has(vin))) {
    forget(since);
    vins = new Set();
    scans.openReport = null;      // it is about the other car; it stays in the list
  }
  for (const vin of seen) vins.add(vin);
  // Knowing the car now does not tell which one the rows already on show came from.
  scans.unconfirmed = mixed;
}

// Before new module results are stored: without proof that it is the same car, old and
// new must not end up in one list.
function separate(since) {
  if (!scans.unconfirmed) return;
  forget(since);
  vins = new Set();
}

function noteReconnect() {
  if (adapterGone && ABOUT_THE_CAR
    .some((name) => (name === "capture" ? scans.capture?.result : scans[name]))) {
    scans.unconfirmed = true;
  }
  adapterGone = false;
}

const shown = () => [scans.unconfirmed, scans.report, ...ABOUT_THE_CAR.map((name) => scans[name])];

let statusVin = null;       // the last one the status gave

// The shell reports every status poll. While a job runs the adapter may be closed for a
// moment to change hands, which is not a disconnect.
export function noteVehicle(status) {
  if (scans.running || status?.job?.busy) return;
  const before = shown();
  if (!status?.attached) { adapterGone = true; statusVin = null; return; }
  noteReconnect();
  // The server read it when it connected and repeats it since. Only a new one is news: a
  // scan may have found another car on the plug meanwhile.
  const vin = status.adapter?.vin || null;
  if (vin !== statusVin) learnVins([vin], Infinity);
  statusVin = vin;
  const after = shown();
  if (before.some((value, index) => value !== after[index])) tell();
}

/* ------------------------------------------------------------- the one task */

let onEvent = () => {};
const task = createTask({ alive: () => true, refreshStatus: () => refreshStatus() },
  { onProgress: (event, job) => { if (scans.running) onEvent(event, job); } });

export function wireScans(shell) { refreshStatus = shell.refreshStatus; }

export function cancelScan() { return task.cancel(); }

// For every button that starts something on the adapter: true, with a message, while a
// check or a scan is using it.
export function blockedByScan() {
  if (!scans.running) return false;
  const what = { check: "The pre-trip check on the Dashboard", repair: "The scan of a repair",
    scan: "The scan on Modules & codes", capture: "The capture",
    report: "The report from the car" }[scans.running.kind];
  toast(`${what} is still running. Wait for it, or press Stop at the top of the page.`, "warn");
  return true;
}

function begin(kind, text, options = null, repair = null) {
  if (blockedByScan()) return false;
  noteReconnect();
  task.begin();
  scans.running = { kind, text, fraction: 0, started: Date.now(), options, repair };
  tell();
  return true;
}

function finish() {
  scans.running = null;
  adapterGone = false;
  task.end();
  tell();
}

function show(text, fraction) {
  Object.assign(scans.running, { text, fraction });
  tell("progress");
}

const waiting = (job) => job.state === "queued";
const WAITING = "Waiting for the adapter: something else is still being read…";

/* ---------------------------------------------------------- storing results */

const bySameModule = (a) => (b) => a.bus === b.bus && a.request_id === b.request_id;

function storeCodes(result, { bus, start, end }, at) {
  const rows = (result.modules || []).map((row) => ({ ...row, bus: row.bus || bus, at }));
  // Nothing was read, so nothing is known better than before.
  if (!rows.length && scans.codes) return;
  // The assistant sends the last check along; what is stored here is newer than that.
  lastPretrip.checks = null;
  const narrow = bus !== WHOLE_CAR.bus || start !== WHOLE_CAR.start || end !== WHOLE_CAR.end;
  const whole = !narrow && !result.cancelled;
  // A stopped or narrower scan did not ask every module. The older answers of the rest
  // stay, each with its own time, so a fault cannot vanish because of it.
  const kept = whole ? [] : (scans.codes?.rows || [])
    .filter((old) => !rows.some(bySameModule(old)));
  // The plug can move to another car without the adapter noticing.
  if (kept.length && !result.vin) mixed = scans.unconfirmed = true;
  scans.codes = { at, rows: [...rows, ...kept],
    last: { rows, narrow, cancelled: Boolean(result.cancelled) } };
}

export function readCodes(rows) {
  return rows.filter((row) => row.status === "ok").flatMap((row) => row.dtcs || []);
}

// What decides whether two reads of the engine's codes say the same.
const engineKey = (answer) => JSON.stringify(["stored", "pending", "permanent"]
  .map((kind) => answer?.[kind]?.map((dtc) => dtc.code).sort() ?? null));

function storeEngine(answer, since) {
  learnVins([answer.vin], since);
  scans.engine = { at: Date.now(), answer };
  scans.freeze = null;
}

/* ------------------------------------------------------- the pre-trip check */

const severity = (level) => ["ATTENTION", "DO_NOT_DRIVE"].indexOf(level);

export async function runCheck() {
  if (!begin("check", "Reading the engine codes…")) return;
  const { started } = scans.running;
  const problems = new Set();
  let base = 0;
  let share = 0;
  onEvent = (event, job) => {
    if (waiting(job)) { show(WAITING, base); return; }
    const inside = scanFraction(event, { buses: ["can-c", "can-ihs"], readsAfter: true });
    show(event.request_id && event.bus ? `Asking the car's modules (${busLabel(event.bus)}, `
      + `${event.request_id})…` : scans.running.text, base + (inside ?? 0) * share);
  };
  const part = async (text, from, size, name, call) => {
    if (task.cancelled) return null;
    [base, share] = [from, size];
    show(text, from);
    try { return await task.step(name, call); }
    catch (error) { problems.add(plainError(error)); return null; }
  };
  scans.checkError = null;
  announce("The check of the car has started.");
  try {
    const engine = await part("Reading the engine codes…", 0, 0.05, "obd-dtc", api.obdDtc);
    if (engine) storeEngine(engine, started);
    const readiness = await part("Reading the emissions self-tests…", 0.05, 0.05,
      "obd-readiness", api.obdReadiness);
    let scan = await part("Asking the car's modules…", 0.1, 0.9, "uds-dtc-all",
      () => api.udsDtcAll({ ...WHOLE_CAR, timeout_ms: 100 }));
    learnVins([scan?.vin], started);
    // A check stopped before the modules had their turn did not find the car silent.
    if (!scan && task.cancelled) scan = { modules: [], cancelled: true };
    separate(started);
    // The code scan searches for the modules itself, so its list is the discovery.
    const { vin: _vin, ...generic } = engine || {};
    const checks = { discovery: scan, dtcs: scan, generic: engine ? generic : null, readiness };
    // Before the verdict: if that fails, the new codes still show the old one is outdated.
    if (scan) {
      storeCodes(scan, WHOLE_CAR, Date.now());
      scans.partial = Boolean(scan.cancelled);
    }
    let verdict = await api.pretripVerdict(checks);
    const at = Date.now();
    const last = scans.check;
    // A check that could not read everything does not take back what an earlier one said.
    // Nor does one in which a module that had codes then cannot report them any more.
    const worse = [last && { at: last.at, level: last.verdict.level,
      modules: withCodes(last.scan) }, last?.earlier].find((one) => one
        && (verdict.missing?.length || one.modules.some((id) => verdict.unchecked?.includes(id)))
        && severity(one.level) > severity(verdict.level)) || null;
    if (worse && verdict.level === "READY") {
      verdict = { ...verdict, level: worse.level, next_steps: [`Have what the check at ${
        clockOf(worse.at)} found looked at. A module that had a code then cannot report codes `
        + "now, so this check cannot tell whether it is gone."] };
    }
    scans.check = { at, verdict, scan, readiness, problems: [...problems],
      engineKey: engineKey(engine), earlier: worse };
    lastPretrip.checks = checks;
    announce(["Check finished", verdictLevel(verdict.level)[1], verdict.reasons?.[0],
      verdict.next_steps?.[0]].filter(Boolean).join(". "));
  } catch (error) {
    scans.checkError = error;
    announce(`The check failed. ${plainError(error)}`);
  } finally {
    finish();
  }
}

/* ------------------------------------------------------ the scans of a repair */

// The server stores the result with the repair; the screen reads it from there.
export async function runRepairScan(id, kind) {
  if (!begin("repair", "Reading the engine…", null, id)) return;
  scans.repair = null;
  const { started } = scans.running;
  onEvent = (event, job) => {
    if (waiting(job)) { show(WAITING, 0); return; }
    // A repair can start from an older scan of one network; the bar is then only rough.
    const inside = scanFraction(event, { buses: ["can-c", "can-ihs"], readsAfter: true });
    if (event.request_id) {
      show(`Reading the car's modules (${busLabel(event.bus)}, ${event.request_id})…`,
        0.05 + 0.95 * (inside ?? 0));
    }
  };
  announce("The scan has started.");
  let outcome = null;
  try {
    const result = await task.step("repair-scan", () => api.repairScan(id, kind));
    outcome = { id, added: Boolean(result?.added), cancelled: task.cancelled };
    learnVins([result?.repair?.vin], started);
    announce(outcome.added ? "The scan has finished and is saved with the repair."
      : "The scan ended without a result.");
  } catch (error) {
    outcome = { id, added: false, cancelled: false, error };
    announce(`The scan failed. ${plainError(error)}`);
  } finally {
    scans.repair = outcome;
    finish();
  }
}

/* ------------------------------------------------- capture and report */

// One read that is one job, with its settings. `done` stores what came of it and
// returns what to announce. The callers return false when something else is running.
async function runWhole(kind, title, options, job, call, done) {
  if (!begin(kind, `${title}…`, options)) return;
  const { started } = scans.running;
  const buses = options.bus === "both" ? ["can-c", "can-ihs"] : [options.bus];
  let last = null;
  onEvent = (event, state) => {
    if (waiting(state)) { show(WAITING, 0); return; }
    if (kind === "capture" && event.kind === "module" && event.request_id !== last) {
      last = event.request_id;
      scans.captureLog.push({ at: Date.now(), text: `Read module ${last}` });
    }
    const inside = scanFraction(event, { start: options.start, end: options.end, buses });
    show(event.request_id ? `${title}: ${busLabel(event.bus || options.bus)}, `
      + `${event.request_id}…` : scans.running.text, inside ?? scans.running.fraction);
  };
  announce(`${title} has started.`);
  let outcome = "";
  try {
    const result = await task.step(job, call);
    // A typed VIN is the user's word, not something this car said.
    learnVins(options.vin
      ? [result?.vin_mismatch?.reported, ...(result?.modules || []).map((row) => row.vin)]
      : [result?.vin ?? result?.vehicle?.vin], started);
    if (kind === "capture" && result) separate(started);
    outcome = done({ result });
  } catch (error) {
    learnVins([error.detail?.reported], started);
    outcome = done({ error });
  } finally {
    finish();
    announce(outcome);
  }
}

export function runCapture(options) {
  if (blockedByScan()) return false;
  scans.captureLog = [{ at: Date.now(), text: "Capture started" }];
  const log = (text, status) => scans.captureLog.push({ at: Date.now(), text, status });
  runWhole("capture", "Capture", options, "uds-capture", () => api.udsCapture(options),
    ({ result, error }) => {
      const at = Date.now();
      if (error) {
        scans.capture = { at, options, error };
        log("Capture failed", "error");
        return `The capture failed. ${plainError(error)}`;
      }
      const whole = result && !result.aborted;
      // Stopped before it began: what an earlier one read is still there.
      if (result) scans.capture = { at, options, result };
      log(whole ? "Capture complete" : "Capture stopped", whole ? "ok" : "partial");
      return whole ? `The capture has finished: ${countText(result.modules.length, "module")}.`
        : "The capture stopped before it was complete.";
    });
  return true;
}

export function runReport(options) {
  if (blockedByScan()) return false;
  scans.report = null;
  runWhole("report", "Report", options, "reports-dump", () => api.reportDump(options),
    ({ result, error }) => {
      scans.report = { at: Date.now(), options, ...(error ? { error } : { meta: result }) };
      if (error) return `The report failed. ${plainError(error)}`;
      if (!result) return "Stopped. No report was made.";
      scans.openReport = { id: result.id, onePage: false };
      return result.aborted ? "The report is ready, but it is partial." : "The report is ready.";
    });
  return true;
}

// After codes were cleared: nothing read before says how the car is now.
export function forgetResults() {
  forget();
  tell();
}

// What was read since the last check and does not agree with it, as sentences.
export function newerThanCheck() {
  const { check, codes, engine } = scans;
  if (!check) return [];
  const notes = [];
  if (codes && codes.at > check.at) {
    const { rows, narrow, cancelled } = codes.last;
    const kind = cancelled ? " (stopped early)" : narrow ? " (only part of the car)" : "";
    const found = readCodes(rows);
    const active = found.filter((dtc) => dtc.state === "active").length;
    notes.push(`A newer scan at ${clockOf(codes.at)}${kind} found `
      + `${found.some((dtc) => isCounted(dtc) || isPast(dtc)) ? codesLabel(found)[0] : "no codes"}`
      + `${active ? ` (${active} active now)` : ""}. Check the car again.`);
  }
  if (engine && engine.at > check.at && engineKey(engine.answer) !== check.engineKey) {
    notes.push(`The engine codes were read again at ${clockOf(engine.at)} and are not the same. `
      + "Check the car again.");
  }
  return notes;
}

// The engine's own codes, one short read outside the check.
export async function readEngineCodes() {
  const since = Date.now();
  storeEngine(await api.obdDtc(), since);
  tell();
}

// Whether the engine codes on show are missing or from before the adapter came back.
export function engineIsOld() { return !scans.engine || scans.unconfirmed; }

/* --------------------------------------------------------- the module scan */

const STEPS = {
  modules: { job: "uds-modules", text: "Looking for modules", call: api.udsModules },
  codes: { job: "uds-dtc-all", text: "Reading trouble codes", call: api.udsDtcAll },
  identity: { job: "uds-module-info", text: "Reading part numbers and VIN",
    call: api.udsModuleInfo },
};

function note(text, status = null) {
  scans.log.push({ at: Date.now(), text, status });
  tell();
}

// `steps` are names from STEPS; `options` {bus, start, end, timeout_ms, identify}.
export async function runScan(steps, options) {
  if (!begin("scan", "Starting…", options)) return;
  const { identify, ...range } = options;
  const { started } = scans.running;
  const buses = range.bus === "both" ? ["can-c", "can-ihs"] : [range.bus];
  let title = "";
  onEvent = (event, job) => {
    if (waiting(job)) { show(WAITING, 0); return; }
    const done = scanFraction(event, { start: range.start, end: range.end, buses,
      readsAfter: job.name !== STEPS.modules.job });
    show(event.request_id ? `${title}: ${busLabel(event.bus || range.bus)}, ${event.request_id}…`
      : `${title}…`, done ?? 0);
  };
  Object.assign(scans, { scanError: null, silent: false, partial: false });
  announce("The scan has started.");
  let outcome = "";
  try {
    for (const [index, name] of steps.entries()) {
      const { job, text, call } = STEPS[name];
      title = steps.length > 1 ? `Step ${index + 1} of ${steps.length}: ${text}` : text;
      show(`${title}…`, 0);
      note(`${text}…`);
      const result = await task.step(job, () => call(name === "modules"
        ? { ...range, identify } : range));
      if (result) outcome = keep(name, range, result, started);
      if (task.cancelled) break;
    }
    if (task.cancelled) {
      scans.partial = true;
      note("Stopped. The results below are incomplete.", "cancelled");
      outcome = "Scan stopped. The results are incomplete.";
    } else outcome = `Scan finished. ${outcome}`;
  } catch (error) {
    scans.partial = true;
    scans.scanError = { error, steps, options };
    outcome = `The scan failed. ${plainError(error)}`;
  } finally {
    finish();
    announce(outcome);
  }
}

function keep(name, range, result, started) {
  const rows = result.modules || [];
  const at = Date.now();
  const named = name === "codes" ? [result.vin] : name === "modules" ? rows.map((row) => row.vin)
    : rows.filter((row) => row.did === "F190" && row.status === "ok").map((row) => row.ascii);
  learnVins(named, started);
  separate(started);
  if (name === "codes") storeCodes(result, range, at);
  else scans[name] = { at, bus: range.bus, rows };
  if (!rows.length) {
    if (!result.cancelled) scans.silent = true;
    note("No module answered", "no_response");
    return "No module answered.";
  }
  const text = name === "modules" ? `${countText(rows.length, "module")} answered`
    : name === "codes" ? codesSummary(rows) : countText(rows.length, "answer");
  note(text, name === "modules" ? "ok" : null);
  return scans.codes ? codesSummary(scans.codes.last.rows) : text;
}

function codesSummary(rows) {
  const read = rows.filter((row) => row.status === "ok");
  if (!read.length) return "No module's codes could be read";
  const failed = rows.length - read.length;
  const past = readCodes(read).filter(isPast).length;
  return `${countText(readCodes(read).filter(isCounted).length, "trouble code")}`
    + `${past ? ` and ${countText(past, "past code")}` : ""} in ${countText(read.length, "module")}`
    + `${failed ? `; ${failed} could not be read` : ""}`;
}
