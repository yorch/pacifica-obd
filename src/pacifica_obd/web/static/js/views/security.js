// Security access, UDS 0x27 (#/security): choose the algorithm offline, preview the
// key against a real seed, then send that key after a typed confirmation.
// The server holds the previewed seed for a short time; this page never asks for a
// second one by itself, and a link can fill in the form but never start a step.

import { h, mount, on } from "../dom.js";
import { api } from "../api.js";
import {
  card, pill, banner, errorState, dataTable, field, keyValues, loadingState,
} from "../components.js";
import { confirmSend, outcomeCard } from "../outcome.js";
import { targetPicker } from "../target.js";

const NOTICE = "Experimental: unlock-then-write follows the UDS standard but has not been "
  + "verified on a vehicle.";

export function render(root, ctx) {
  const { params } = ctx;
  let edition = 0;            // counts edits of the form
  const writesEnabled = ctx.status?.health?.read_only === false;
  const picker = targetPicker(ctx, { module: params.get("module") || "", bus: params.get("bus"),
    onChange: edited });
  const input = (label, value, options = {}) => {
    const node = field({ label, value, mono: true, ...options });
    return { node, get: () => node.querySelector("input").value.trim() };
  };
  const level = input("Level (odd number)", params.get("level") || "1", { type: "number" });
  const device = input("Device ID (optional)", params.get("device_id") || "",
    { placeholder: "e.g. 11871" });
  const variant = input("Variant (optional)", params.get("variant") || "",
    { placeholder: "e.g. 64" });
  const supplier = input("Supplier (optional)", params.get("supplier") || "",
    { placeholder: "e.g. 00C3" });
  const timeout = input("Timeout (ms)", params.get("timeout_ms") || "100", { type: "number" });

  const hint = (text) => h("div", { dataset: { hint: text } }, h("p.sub", { text }));
  const explainBox = hint("Works without the car. Shows which algorithm the bundled table gives "
    + "for this module.");
  const seedBox = hint("Asks the module for its challenge (the seed). No key is sent.");
  const previewBox = hint("Reads the seed, computes the key and shows the exact bytes. The key is "
    + "not sent.");
  const resultBox = hint(writesEnabled
    ? "The result appears here after you confirm a previewed key."
    : "This server is read-only, so a key cannot be sent.");
  const step = (text, onClick) => h("button.btn.btn--sm", { type: "button", text, onClick });

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Security access (0x27)" }),
      h("div.sub", { text: "Unlocks a module so that a protected value can be written. A wrong "
        + "key can lock the module for some time." }))),
    banner(writesEnabled ? NOTICE
      : `${NOTICE} This server is read-only: everything except sending works.`,
      writesEnabled ? "warn" : "info"),
    card({ title: "1. Choose the module and its algorithm", actions: step("Explain", explain),
      body: h("div.stack", null, h("div.grid.grid--form", null, picker.fields, level.node,
        device.node, variant.node, supplier.node, timeout.node), explainBox) }),
    card({ title: "2. Read the seed (optional)", actions: step("Read seed", readSeed),
      body: seedBox }),
    card({ title: "3. Preview the key", actions: step("Preview key", preview), body: previewBox }),
    card({ title: "4. Send the key", body: resultBox }));

  for (const item of [level, device, variant, supplier]) {
    on(item.node.querySelector("input"), "input", edited);
  }

  // Everything on the page belongs to what was in the form. Editing the form drops it,
  // so a key previewed for one module never sits under another module's name.
  function edited() {
    edition += 1;
    for (const box of [explainBox, seedBox, previewBox, resultBox]) {
      mount(box, h("p.sub", { text: box.dataset.hint }));
    }
  }

  function target({ offline = false } = {}) {
    const { module, bus } = picker.require();
    const body = { module, level: Number(level.get() || "1") };
    if (!offline) Object.assign(body, { bus, timeout_ms: Number(timeout.get() || "100") });
    if (device.get()) body.device_id = device.get();
    if (variant.get()) body.variant_id = variant.get();
    if (supplier.get()) body.supplier = supplier.get();
    return body;
  }

  async function show(box, text, call, view, { keep = false } = {}) {
    const asked = edition;
    // An answer that arrives after the form changed is about another target.
    const current = () => ctx.alive() && (keep || asked === edition);
    mount(box, loadingState(text));
    try {
      const result = await call();
      if (current()) mount(box, view(result));
    } catch (error) { if (current()) mount(box, errorState(error)); }
  }

  function explain() {
    return show(explainBox, "Looking up the algorithm…",
      async () => api.securityExplain(target({ offline: true })), explainCard);
  }

  function explainCard(info) {
    const unused = Object.entries(info.ignored_ids || {}).map(([key, value]) =>
      `${key.replace(/_/g, " ")} ${value}`);
    const ignored = unused.length
      ? banner(`Not used for the choice, because the table does not know them: `
      + `${unused.join(", ")}.`, "warn")
      : null;
    if (info.status === "resolved") {
      return h("div.stack", null, ignored, h("div.row", null, pill("resolved", "ok")),
        keyValues([["Module", info.ecu], ["Request ID", info.request_id],
          ["Algorithm", info.algorithm]]));
    }
    const candidates = (info.candidates || []).map((item) => ({ algorithm: item.algorithm,
      selectors: (item.selectors || []).map((one) => `${one.field}=${one.value}`).join(", ") }));
    return h("div.stack", null, ignored,
      banner(`${reasonOf(info)}. No key is computed until exactly one algorithm fits.`, "warn"),
      candidates.length ? dataTable({ rows: candidates, columns: [
        { key: "algorithm", label: "Possible algorithm", mono: true },
        { key: "selectors", label: "Applies when", mono: true }] }) : null);
  }

  // The reason names command-line options; here they are the fields above.
  function reasonOf(info) {
    const text = (info.reason || "No single algorithm fits this module").replace(/ \(--[a-z-]+\)/g, "");
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function readSeed() {
    return show(seedBox, "Asking for the seed…", async () => api.securitySeed(target()), (result) =>
      (result.status === "ok" ? keyValues([["Module", result.module], ["Seed", result.seed],
        ["Raw reply", result.raw]]) : outcomeCard(result)));
  }

  function preview() {
    return show(previewBox, "Reading the seed and computing the key…",
      async () => api.securityPreview(target()), previewCard);
  }

  function previewCard(result) {
    if (!result.confirm_token) {
      // Only "no algorithm fits" is about the table. Anything else is what the module
      // answered (a lockout, already unlocked), and must be shown as that.
      return ["ambiguous", "unmapped"].includes(result.status)
        ? explainCard(result) : outcomeCard(result);
    }
    return h("div.stack", null,
      keyValues([["Module", result.module], ["Network", result.bus],
        ["Algorithm", result.algorithm], ["Seed", result.seed], ["Key", result.key]]),
      h("div.wirerequest", null, h("div.eyebrow", { text: "Exact request, not sent yet" }),
        h("code.mono.code-line", { text: result.request })),
      writesEnabled ? confirmSend(ctx, result, { seconds: 30, onSend: () => send(result),
        title: "Send this key?",
        warning: "A wrong key can lock the module. On 2018 and newer cars the Security Gateway "
          + "usually blocks this.",
        hint: `Type ${result.module} to send the key you previewed.` }) : null);
  }

  function send(result) {
    return show(resultBox, "Sending the key…", async () => api.securityUnlock({
      confirm_token: result.confirm_token, acknowledgement: result.module }), (response) =>
      h("div.stack", null, outcomeCard(response, [["Level", response.level]]),
        response.unlocked && response.hold_remaining_s ? h("p.sub", null,
          `It stays unlocked for about ${Math.round(response.hold_remaining_s)} s, as long as `
            + `only this `
          + "module is used. ",
          h("a", { href: `#/writes?module=${response.module}&bus=${response.bus}`,
            text: "Go to Guarded writes" })) : null), { keep: true });
  }

  return {};
}
