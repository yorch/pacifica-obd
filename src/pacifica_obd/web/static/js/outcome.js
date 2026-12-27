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

// The module's own words for "stop trying": another key makes the wait longer.
const LOCKED_OUT = {
  36: "Too many wrong keys: the module has locked itself for a while. Do not try again now; "
    + "another attempt can make the wait longer.",
  37: "The module is locked for now, after earlier wrong keys. Wait before trying again; another "
    + "attempt can make the wait longer.",
};

// A step that sends no key and no value (`sent` is false) cannot have changed anything.
const NOT_SENT = {
  no_response: "The module did not answer. No key was sent.",
  wrong_responder: "A different module answered. No key was sent.",
  pending: "The module is still busy. No key was sent. Try again in a moment.",
  negative: "The module refused to give a seed. No key was sent.",
  cancelled: "Stopped. No key was sent.",
};

function describe(result) {
  const lockout = LOCKED_OUT[result.nrc];
  if (lockout) return ["err", result.sent === false ? `${lockout} No key was sent.` : lockout];
  if (result.sent === false && NOT_SENT[result.status]) return ["warn", NOT_SENT[result.status]];
  if (TEXT[result.status]) return TEXT[result.status];
  return ["warn", `The result was "${result.status}". ${result.sent === false
    ? "No key was sent." : UNKNOWN}`];
}

export function outcomeCard(result, rows = []) {
  const [kind, text] = describe(result);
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
  const end = Date.now() + left * 1000;     // a sleeping tab runs timers late
  const note = h("span.sub", { role: "status" });
  let dialog = null;
  const button = h("button.btn.btn--danger", { type: "button", text: "Confirm and send",
    onClick: () => {
      dialog = typedConfirm({ title, warning, hint, request: preview.request,
        module: preview.module, onConfirm: (close) => {
          close();
          // Whether it was sent is the server's answer to give, not this button's.
          finish("Used. Preview again for another one.");
          onSend();
        } });
    } });
  function finish(text) {
    clearInterval(timer);
    button.disabled = true;
    note.textContent = text;
  }
  const show = () => { note.textContent = `Valid for ${left} s.`; };
  const timer = setInterval(() => {
    // The form can drop a preview while its dialog is closed; then there is nothing to do.
    if (!ctx.alive() || !button.isConnected) { clearInterval(timer); return; }
    left = Math.ceil((end - Date.now()) / 1000);
    if (left > 0) { show(); return; }
    dialog?.close();
    finish("Expired. Nothing was sent. Preview again.");
  }, 1000);
  show();
  return h("div.row", null, button, note);
}
