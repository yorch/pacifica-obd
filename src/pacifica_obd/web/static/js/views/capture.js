// Capture (#/capture): read every module's codes and identity and save it all.
// A capture that stopped part way is shown as partial, with what it did read. It runs in
// scans.js, so leaving the screen loses neither a capture that is running nor its result.

import { h, mount } from "../dom.js";
import { api } from "../api.js";
import {
  card, emptyState, errorState, field, select, progressBar, banner, tonePill, feed, feedRow,
  codesLabel, keyValues, vinConflict,
} from "../components.js";
import { clockOf, countText, dateTimeOf, plainError } from "../format.js";
import { cancelScan, readCodes, RECONNECTED, runCapture, scans, subscribe } from "../scans.js";
import { busOptions, powertrainText } from "../vehicle.js";

export function render(root, ctx) {
  const control = (node) => node.querySelector("select, input");
  const capturing = () => scans.running?.kind === "capture";
  const given = (capturing() ? scans.running : scans.capture)?.options || {};
  // A capture is a record of the whole car, so it starts on both networks whatever the
  // default is; the user can narrow it.
  const busField = select({ label: "Network", value: given.bus || "both",
    options: busOptions({ both: true }) });
  const vinField = field({ label: "VIN (optional)", mono: true, value: (capturing() && given.vin) || "",
    placeholder: "Read from the car if empty" });
  const startField = field({ label: "First address", value: given.start || "700", mono: true });
  const endField = field({ label: "Last address", value: given.end || "7FF", mono: true });
  const timeoutField = field({ label: "Wait per address (ms)", mono: true,
    value: String(given.timeout_ms || 100), type: "number" });
  // Settings of the last capture must not work unseen.
  const narrow = (given.start || "700") !== "700" || (given.end || "7FF") !== "7FF"
    || (given.timeout_ms || 100) !== 100;
  const progress = progressBar();
  const progressText = h("p.sub");
  const progressBox = h("div.stack", { hidden: true }, progress, progressText);
  const log = feed({ placeholder: "No capture yet." });
  const summary = h("div.stack");
  const runButton = h("button.btn.btn--primary", { type: "button", text: "Start capture",
    onClick: () => run() });
  const cancelButton = h("button.btn.btn--danger", { type: "button", text: "Cancel", disabled: true,
    onClick: cancelScan });

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Capture" }),
      h("div.sub", { text: "Reads the trouble codes and identity of every module and saves them, "
        + "so you can compare or share them later. It only reads, and can take several minutes." }))),
    card({ title: "Capture the whole car", body: h("div.stack", null,
      h("div.row", null, busField, vinField, runButton, cancelButton),
      h("p.sub", { text: "Type the VIN only if the car does not report it by itself." }),
      h("details.module", { open: narrow }, h("summary", null, h("span", { text: "Address range and timing" })),
        h("div.module-body", null, h("div.row", null, startField, endField, timeoutField))),
      progressBox, log) }),
    card({ title: "Result", body: summary }));

  function run({ vin = control(vinField).value.trim() || null, allowMismatch = false } = {}) {
    return runCapture({ bus: control(busField).value, start: control(startField).value,
      end: control(endField).value, timeout_ms: Number(control(timeoutField).value) || 100, vin,
      allow_vin_mismatch: allowMismatch });
  }

  let logged = null;           // the log on show, and how many of its lines
  function renderProgress() {
    if (capturing()) {
      progress.update(scans.running.fraction);
      progressText.textContent = scans.running.text;
    }
    const lines = scans.captureLog;
    if (logged?.lines !== lines) {
      logged = { lines, count: 0 };
      mount(log, lines.length ? null : h("div.sub", { text: "No capture yet." }));
    }
    for (const line of lines.slice(logged.count)) feedRow(log, line.text, line.status, line.at);
    logged.count = lines.length;
  }

  let shown;                   // redrawn only when it is another result: it has buttons
  function renderAll() {
    runButton.disabled = capturing();
    cancelButton.disabled = !capturing();
    progressBox.hidden = !capturing();
    renderProgress();
    const { capture, unconfirmed } = scans;
    if (shown && shown[0] === capture && shown[1] === unconfirmed) return;
    shown = [capture, unconfirmed];
    if (!capture) {
      mount(summary, emptyState({ icon: "download", title: "Nothing captured yet",
        hint: "Connect to the car with the ignition on, then press Start capture." }));
    } else if (capture.error) {
      mount(summary, h("p.sub", { text: `Tried at ${clockOf(capture.at)}.` }),
        errorState(capture.error, { onRetry: () => run() }));
    } else renderResult(capture.result, capture.at);
  }

  function stopReason(result) {
    const other = result.vin_mismatch;
    if (other && result.aborted) {
      return vinConflict(other, {
        useCar: () => { if (run({ vin: null })) control(vinField).value = ""; },
        useTyped: () => run({ vin: other.entered, allowMismatch: true }),
      });
    }
    if (result.cancelled) return banner("Partial: you stopped the capture. What was read is saved.",
      "warn");
    if (result.aborted) return banner(`Partial: ${plainError(result.aborted).replace(/\.$/, "")}. `
      + "What was read is saved.",
      "warn");
    return null;
  }

  // "No codes" is only good news when every module had its turn.
  function codesPill(modules, codes, aborted) {
    if (!modules) return tonePill("Codes not read", "idle");
    const [words, tone] = codesLabel(codes);
    if (tone !== "ok") return tonePill(words, tone);
    return aborted ? tonePill("No codes so far", "idle") : tonePill("No trouble codes", "ok");
  }

  function renderResult(result, at) {
    const records = result.dtcs || [];
    const read = records.filter((item) => (item.status || "ok") === "ok");
    const codes = readCodes(read.map((item) => ({ ...item, status: "ok" })));
    const unread = records.length - read.length;
    mount(summary, stopReason(result), scans.unconfirmed ? banner(RECONNECTED, "warn") : null,
      ctx.status?.health?.demo ? banner("DEMO: this capture is of a made-up car.", "demo") : null,
      h("div.row", null,
        tonePill(countText(result.modules.length, "module"), "info"),
        codesPill(read.length, codes, result.aborted),
        unread ? tonePill(`${countText(unread, "module")} did not give codes`, "warn") : null),
      keyValues([["VIN", result.vin || "not known"],
        ["Drive system", powertrainText(result.powertrain) || "not known"],
        ["Finished", dateTimeOf(new Date(at).toISOString())]], { sans: true }),
      h("div.row", null,
        h("a.btn.btn--sm", { href: "#/reports", text: "Make a report" }),
        h("a.btn.btn--sm", { href: "#/db?table=dtcs", text: "See the saved codes" })));
  }

  const unsubscribe = subscribe((what) => (what === "progress" ? renderProgress() : renderAll()));
  renderAll();
  return { dispose: unsubscribe };
}
