// What a request that changes the car reports back, in words, and the one button
// that sends it. Shared by Security and Guarded writes.
//
// Several outcomes mean "nobody knows whether it happened". Those say so, and no
// screen offers to send the same request again.

import { h } from "./dom.js";
import { banner, keyValues, pill, typedConfirm } from "./components.js";

const UNKNOWN = "The outcome is not known: it may have taken effect. Read the module again to find "
  + "out. Do not send it a second time.";

const TEXT = {
  ok: ["ok", "The module accepted it."],
  unlocked: ["ok", "The module is unlocked."],
  already_unlocked: ["ok", "The module is already unlocked. No key is needed."],
  pending: ["warn", `The module is still working on it. ${UNKNOWN}`],
  no_response: ["warn", `The module did not answer. ${UNKNOWN}`],
  wrong_responder: ["warn", `A different module answered. ${UNKNOWN}`],
  unexpected: ["warn", `The reply was not a confirmation. ${UNKNOWN}`],
  not_sent: ["warn", "The adapter did not accept the command. Nothing was sent to the car."],
  session_lapsed: ["warn",
    "The diagnostic session ended before the key was sent. Nothing was sent. "
    + "Preview the key again."],
  rejected: ["err",
    "The module refused it. Nothing changed. Repeated wrong keys can lock the module."],
  negative: ["err", "The module refused it. Nothing changed."],
  no_key_provider: ["warn", "No key can be computed for this module. No key was sent."],
  malformed: ["warn", "The module's reply could not be understood. No key was sent."],
  key_error: ["warn", "The key could not be computed. No key was sent."],
  key_overflow: ["warn", "The computed key has the wrong size. No key was sent."],
};

export function outcomeCard(result, rows = []) {
  const [kind, text] = TEXT[result.status] || ["warn",
    `The result was "${result.status}". ${UNKNOWN}`];
  const audit = result.audit;
  return h("div.stack", null,
    banner(text, kind),
    h("div.row", null, pill(result.status, result.status)),
    keyValues([["Module", result.module], ["Network", result.bus], ...rows,
      ["Reason (NRC)", result.nrc && [result.nrc, result.nrc_text].filter(Boolean).join(": ")],
        ["Raw reply", result.raw]]
      .filter(([, value]) => value !== null && value !== undefined && value !== "")),
    audit ? h("p.sub", { text: audit.stored ? "Written to the local audit log."
      : "The local audit log did not record this. Note it down." }) : null);
}

// "Confirm and send" for one preview. It works once and stops when the preview
// expires, because the server refuses both and a second press must not look possible.
export function confirmSend(ctx, preview, { title, warning, hint, seconds, onSend }) {
  let left = Math.floor(preview.expires_in_s || seconds);
  const note = h("span.sub");
  const button = h("button.btn.btn--danger", { type: "button", text: "Confirm and send",
    onClick: () =>
    typedConfirm({ title, warning, hint, request: preview.request, module: preview.module,
      onConfirm: (close) => {
        close();
        finish("Sent. Preview again for another one.");
        onSend();
      } }) });
  function finish(text) {
    clearInterval(timer);
    button.disabled = true;
    note.textContent = text;
  }
  const show = () => { note.textContent = `Valid for ${left} s.`; };
  const timer = setInterval(() => {
    if (!ctx.alive()) { clearInterval(timer); return; }
    left -= 1;
    if (left <= 0) finish("Expired. Preview again."); else show();
  }, 1000);
  show();
  return h("div.row", null, button, note);
}
