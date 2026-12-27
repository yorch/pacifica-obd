// Capture (#/capture): read every module's codes and identity and save it all.
// A capture that stopped part way is shown as partial, with what it did read.

import { h, mount } from "../dom.js";
import { api } from "../api.js";
import {
  card, emptyState, errorState, field, select, progressBar, banner, tonePill, feed, feedRow,
  codesLabel, keyValues, vinConflict,
} from "../components.js";
import { countText, dateTimeOf, plainError } from "../format.js";
import { createTask, scanFraction } from "../jobs.js";
import { blockedByScan, readCodes } from "../scans.js";
import { busOptions, powertrainText } from "../vehicle.js";

export function render(root, ctx) {
  const control = (node) => node.querySelector("select, input");
  // A capture is a record of the whole car, so it starts on both networks whatever the
  // default is; the user can narrow it.
  const busField = select({ label: "Network", value: "both", options: busOptions({ both: true }) });
  const vinField = field({ label: "VIN (optional)", mono: true,
    placeholder: "Read from the car if empty" });
  const startField = field({ label: "First address", value: "700", mono: true });
  const endField = field({ label: "Last address", value: "7FF", mono: true });
  const timeoutField = field({ label: "Wait per address (ms)", value: "100", mono: true,
    type: "number" });
  const progress = progressBar();
  const progressBox = h("div", { hidden: true }, progress);
  const log = feed({ placeholder: "No capture yet." });
  const summary = h("div.stack", null, emptyState({ icon: "download", title: "Nothing captured yet",
    hint: "Connect to the car with the ignition on, then press Start capture." }));
  const runButton = h("button.btn.btn--primary", { type: "button", text: "Start capture",
    onClick: () => run() });
  const cancelButton = h("button.btn.btn--danger", { type: "button", text: "Cancel", disabled: true,
    onClick: () => task.cancel() });

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Capture" }),
      h("div.sub", { text: "Reads the trouble codes and identity of every module and saves them, "
        + "so you can compare or share them later. It only reads, and can take several minutes." }))),
    card({ title: "Capture the whole car", body: h("div.stack", null,
      h("div.row", null, busField, vinField, runButton, cancelButton),
      h("p.sub", { text: "Type the VIN only if the car does not report it by itself." }),
      h("details.module", null, h("summary", null, h("span", { text: "Address range and timing" })),
        h("div.module-body", null, h("div.row", null, startField, endField, timeoutField))),
      progressBox, log) }),
    card({ title: "Result", body: summary }));

  let buses = [];
  let lastModule = null;
  const task = createTask(ctx, {
    onProgress(event) {
      const done = scanFraction(event, { start: control(startField).value,
        end: control(endField).value, buses });
      if (done !== null) progress.update(done);
      if (event.kind === "module" && event.request_id !== lastModule) {
        lastModule = event.request_id;
        feedRow(log, `Read module ${event.request_id}`);
      }
    },
  });

  async function run({ vin = control(vinField).value.trim() || null, allowMismatch = false } = {}) {
    if (task.running || blockedByScan()) return;
    const bus = control(busField).value;
    buses = bus === "both" ? ["can-c", "can-ihs"] : [bus];
    task.begin();
    runButton.disabled = true;
    cancelButton.disabled = false;
    progress.update(0);
    progressBox.hidden = false;
    feedRow(log, "Capture started");
    try {
      const result = await task.step("uds-capture", () => api.udsCapture({
        bus, start: control(startField).value, end: control(endField).value,
        timeout_ms: Number(control(timeoutField).value) || 100, vin,
          allow_vin_mismatch: allowMismatch,
      }));
      if (!ctx.alive()) return;
      if (result) renderResult(result);
      feedRow(log, result && !result.aborted ? "Capture complete" : "Capture stopped",
        result && !result.aborted ? "ok" : "partial");
    } catch (error) {
      if (ctx.alive()) mount(summary, errorState(error, { onRetry: () => run() }));
    } finally {
      task.end();
      runButton.disabled = false;
      cancelButton.disabled = true;
      progressBox.hidden = true;
    }
  }

  function stopReason(result) {
    const other = result.vin_mismatch;
    if (other && result.aborted) {
      return vinConflict(other, {
        useCar: () => { control(vinField).value = ""; run({ vin: null }); },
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

  function renderResult(result) {
    const records = result.dtcs || [];
    const read = records.filter((item) => (item.status || "ok") === "ok");
    const codes = readCodes(read.map((item) => ({ ...item, status: "ok" })));
    const unread = records.length - read.length;
    mount(summary, stopReason(result),
      ctx.status?.health?.demo ? banner("DEMO: this capture is of a made-up car.", "demo") : null,
      h("div.row", null,
        tonePill(countText(result.modules.length, "module"), "info"),
        codesPill(read.length, codes, result.aborted),
        unread ? tonePill(`${countText(unread, "module")} did not give codes`, "warn") : null),
      keyValues([["VIN", result.vin || "not known"],
        ["Drive system", powertrainText(result.powertrain) || "not known"],
        ["Finished", dateTimeOf(new Date().toISOString())]], { sans: true }),
      h("div.row", null,
        h("a.btn.btn--sm", { href: "#/reports", text: "Make a report" }),
        h("a.btn.btn--sm", { href: "#/db?table=dtcs", text: "See the saved codes" })));
  }

  return {};
}
