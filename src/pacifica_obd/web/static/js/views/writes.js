// Guarded writes (#/writes): change one value (0x2E) or run one routine (0x31).
// Preview reads the module and shows the exact bytes; sending needs the module id
// typed in. The forms start empty and a link can only fill them in, so nothing here
// is one press away from a write nobody chose.

import { h, mount, on } from "../dom.js";
import { api } from "../api.js";
import {
  card, banner, errorState, emptyState, keyValues, loadingState, field, select,
} from "../components.js";
import { confirmSend, outcomeCard } from "../outcome.js";
import { targetPicker } from "../target.js";

const RISK = "The Security Gateway usually blocks writes on 2018 and newer cars. This tool cannot "
  + "undo a write, so note the original value first.";
const HEX_PAIRS = /^([0-9A-F]{2})+$/i;
const HEX_ID = /^(0x)?[0-9A-F]{4}$/i;

export function render(root, ctx) {
  const { params } = ctx;
  const head = h("div.view__head", null, h("div", null, h("h1", { text: "Guarded writes" }),
    h("div.sub", { text: "Changes a module's settings or runs one of its routines. For people who "
      + "know exactly which value they want to change." })));
  if (ctx.status?.health?.read_only !== false) {
    mount(root, head, card({ title: "Writing is switched off", body: emptyState({ icon: "ban",
      title: "This server is read-only",
      hint: "That is the safe default. To write, restart it with --allow-writes; every write then "
        + "still asks for a typed confirmation, and the car's Security Gateway may refuse it." }) }));
    return {};
  }

  const input = (label, key, placeholder) => {
    const node = field({ label, value: params.get(key) || "", placeholder, mono: true });
    return { node, control: node.querySelector("input"),
             get: () => node.querySelector("input").value.replace(/\s+/g, "") };
  };
  const subField = select({ label: "Action", value: "3", options: [
    { value: "1", label: "Start (1)" }, { value: "2", label: "Stop (2)" },
    { value: "3", label: "Ask for results (3)" }] });

  const did = input("Identifier (DID)", "did", "4 hex digits");
  const data = input("New value (hex)", "data", "e.g. 0A1B");
  const rid = input("Routine ID", "rid", "4 hex digits");
  const extra = input("Data (hex, optional)", "routine_data", "");

  mount(root, head, banner(RISK, "warn"),
    form({ title: "Write a value (0x2E)", fields: [did, data], nodes: [did.node, data.node],
      filled: () => HEX_ID.test(did.get()) && HEX_PAIRS.test(data.get()),
      preview: (target) => api.writeDidPreview({ ...target, did: did.get(), data: data.get() }),
      confirm: api.writeDidConfirm, question: "Write this value?" }),
    form({ title: "Run a routine (0x31)", fields: [rid, extra],
      nodes: [rid.node, subField, extra.node],
      filled: () => HEX_ID.test(rid.get()) && (!extra.get() || HEX_PAIRS.test(extra.get())),
      preview: (target) => api.routinePreview({ ...target, rid: rid.get(), data: extra.get(),
        sub: Number(subField.querySelector("select").value) }),
      confirm: api.routineConfirm, question: "Run this routine?" }));
  return {};

  function form({ title, fields, nodes, filled, preview, confirm, question }) {
    const previewBox = h("div", null,
      h("p.sub", { text: "Preview checks that the module answers and shows "
      + "the exact request. Nothing is changed yet." }));
    const resultBox = h("div");
    const button = h("button.btn", { type: "button", text: "Preview", disabled: true,
      onClick: run });
    const update = () => { button.disabled = !(picker.current().module && filled()); };
    // A preview belongs to what was in the form; editing the form drops it.
    const edited = () => {
      update();
      mount(previewBox,
        h("p.sub", { text: "Preview shows the exact request before anything is sent." }));
    };
    const picker = targetPicker(ctx, { module: params.get("module") || "", bus: params.get("bus"),
      onChange: edited });
    for (const item of fields) on(item.control, "input", edited);
    on(subField, "change", edited);
    update();

    async function run() {
      mount(resultBox);
      mount(previewBox, loadingState("Checking the module. Nothing is changed…"));
      try {
        const { module, bus } = picker.require();
        const result = await preview({ module, bus, timeout_ms: 100 });
        if (ctx.alive()) mount(previewBox, previewCard(result));
      } catch (error) { if (ctx.alive()) mount(previewBox, errorState(error)); }
    }

    function previewCard(result) {
      return h("div.stack", null,
        h("div.wirerequest", null, h("div.eyebrow", { text: "Exact request, not sent yet" }),
          h("code.mono.code-line", { text: result.request })),
        keyValues([["Module", result.module], ["Network", result.bus],
          ["Answers at", result.response_id],
          ["Unlocked", result.unlocked_level ? `yes, level ${result.unlocked_level}` : "no"],
          ...(result.current ? [["Value now", result.current]] : [])]),
        confirmSend(ctx, result, { title: question, warning: RISK, seconds: 120,
          hint: `Type ${result.module} to send ${result.request}.`, onSend: () => send(result) }));
    }

    async function send(result) {
      mount(resultBox, loadingState("Sending…"));
      try {
        const response = await confirm({ confirm_token: result.confirm_token,
          acknowledgement: result.module });
        if (ctx.alive()) mount(resultBox, outcomeCard(response, [["Request", response.request]]));
      } catch (error) { if (ctx.alive()) mount(resultBox, errorState(error)); }
    }

    return card({ title, actions: button, body: h("div.stack", null,
      h("div.grid.grid--form", null, picker.fields, nodes), previewBox, resultBox) });
  }
}
