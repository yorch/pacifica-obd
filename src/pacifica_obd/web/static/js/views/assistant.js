// AI assistant (#/assistant): questions about the car, answered by the model the user
// chose from what this tool has read. It has no way to write to the car, and a link or
// a suggestion only fills in the message: sending is always the user's own click.

import { h, clear, mount, on } from "../dom.js";
import { api } from "../api.js";
import { postStream } from "../stream.js";
import {
  card, pill, banner, toast, modal, untrustedBadge, emptyState, keyValues, checkbox,
  loadingState, select, verdict, verdictLevel,
} from "../components.js";
import { whenOf } from "../format.js";
import { lastPretrip } from "../vehicle.js";
import { article, configState, providerShort, savedProviders } from "../ai.js";

// Each task tells the server which stored data to attach to the question.
const TASKS = [
  ["", "General question", ""],
  ["pretrip", "Is the car all right for a trip?", "Is my car all right for a trip?"],
  ["diagnose", "Explain the codes on this car",
    "Explain the trouble codes on my car in plain words."],
  ["compare", "What changed since the last scan?", "What changed between my last two code scans?"],
  ["report", "Write a report for my mechanic", "Write a short report for my mechanic."],
];

export function render(root, ctx) {
  let config = null;
  let stream = null;
  let conversation = null;     // the server keeps the history under this id
  let answer = null;           // {body, foot, text} of the bubble being written
  let frame = null;

  const settingsLink = (text = "Open Settings") => h("a.btn.btn--sm", { href: "#/settings", text });
  const chipRow = h("div.chips");
  const notice = h("div");
  const transcript = h("div.transcript", { role: "log", "aria-live": "off",
    "aria-label": "Conversation" });
  const announce = h("span.sr-only", { role: "status" });
  const timeline = h("div.timeline");
  const meter = h("div.meter");

  const taskField = select({ label: "Kind of question", value: "",
    options: TASKS.map(([value, label]) => ({ value, label })) });
  const task = taskField.querySelector("select");
  const inputField = h("div.field", null, h("label",
    { for: "assistant-message", text: "Your question" }));
  const input = h("textarea", { id: "assistant-message", class: "composer__input", rows: 3,
    placeholder: "For example: what does code P0420 mean, and is it urgent?" });
  inputField.appendChild(input);
  const toolsField = checkbox({ flush: true,
    label: "Let it look things up while answering (read-only)" });
  const tools = toolsField.querySelector("input");
  const sendButton = h("button.btn.btn--primary", { type: "submit", text: "Send" });
  const stopButton = h("button.btn.btn--danger", { type: "button", text: "Stop", hidden: true,
    onClick: stop });
  const composer = h("form.stack", null, taskField, inputField,
    h("div.row.row--between", null, toolsField, h("div.row", null,
      h("button.btn", { type: "button", text: "Show what will be sent", onClick: preview }),
      stopButton, sendButton)));

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Assistant" }),
      h("div.sub", { text: "Ask about your car in your own words. It answers from what this tool "
        + "has read and saved. It can read; it cannot change anything in the car." }))),
    chipRow, notice,
    card({ title: "Conversation", actions: h("button.btn.btn--sm", { type: "button",
      text: "New conversation", onClick: reset }), body: h("div", null, transcript, announce) }),
    card({ title: "Ask", body: composer }),
    card({ title: "Suggestions", body: h("div.chips", null,
      TASKS.slice(1).map(([value, label, text]) =>
      h("button.chip", { type: "button", text: label, onClick: () => fill(text, value) }))) }),
    h("div.grid.grid--2", null,
      card({ title: "What it looked up", body: timeline }),
      card({ title: "Usage and cost", body: meter })));

  function fill(text, value) {
    input.value = text;
    task.value = TASKS.some(([id]) => id === value) ? value : "";
    input.focus();
  }

  function placeholders() {
    mount(transcript, emptyState({ icon: "sparkles", title: "No messages yet",
      hint: "Type a question below, or start from a suggestion." }));
    mount(timeline, emptyState({ icon: "layers", title: "Nothing looked up",
      hint: "When you let it look things up, every read is listed here." }));
    renderMeter(null);
  }

  /* ------------------------------------------------------- configuration */

  async function loadConfig() {
    try { config = await api.aiConfig(); } catch { config = null; }
    if (!ctx.alive()) return;
    if (!config) { mount(chipRow, pill("AI settings unavailable", "idle")); return; }
    const saved = savedProviders(config).map((id) => providerShort(config, id));
    mount(chipRow, [
      config.provider
        ? `Provider: ${config.preset?.label || providerShort(config, config.provider)}`
        : "No provider chosen",
      !config.provider && saved.length ? `Key saved: ${saved.join(", ")}` : null,
      config.provider ? `Model: ${config.effective_model || config.model || "none"}` : null,
      config.provider ? (config.is_local ? "Runs on this computer"
        : "Runs on the provider's servers") : null,
      config.redact_vin ? "VIN hidden" : "VIN included",
      config.recording === false ? "Conversations not saved: recording is off"
        : config.persist_conversations ? "Conversations saved" : "Conversations not saved",
    ].filter(Boolean).map((text) => pill(text, "idle")));
    renderNotice();
  }

  // Why a question cannot be sent right now, or null. A missing provider is said as
  // such, instead of letting the request fail on whatever the server checks first.
  function setupProblem() {
    if (!config) return null;
    const state = configState(config);
    if (state === "key_without_provider") {
      const provider = config.suggested_provider || savedProviders(config)[0];
      const label = providerShort(config, provider);
      const usable = config.model || config.defaults?.models?.[provider];
      return [`${article(label)} ${label} key is saved, but no provider is chosen.`,
        usable ? h("button.btn.btn--sm", { type: "button", text: `Use ${label}`,
          onClick: () => chooseProvider(provider) }) : settingsLink()];
    }
    if (config.key_notice && config.requires_key) {
      return [`The ${providerShort(config, config.provider)} key cannot be used: `
        + `${config.key_notice}.`, settingsLink("Fix the key")];
    }
    if (state === "provider_without_key") {
      return [`${providerShort(config, config.provider)} is chosen but has no key.`,
        settingsLink("Add key")];
    }
    if (state === "invalid") {
      return [`The AI settings are incomplete: `
        + `${config.state_reason || "open Settings to fix them"}.`, settingsLink()];
    }
    if (state === "unconfigured") {
      return ["The assistant needs a model. Add a provider key, or use a model on this computer.",
        settingsLink("Set up")];
    }
    if (config.force_local_only && !config.is_local) {
      return ["Only local models are allowed, but the chosen one is remote. Choose a local model or "
        + "change the setting.", settingsLink()];
    }
    return null;
  }

  const carDataBlocked = () => Boolean(config?.provider && !config.is_local
    && !config.send_bus_data_to_remote);

  function renderNotice() {
    const problem = setupProblem();
    if (problem) mount(notice, banner(problem[0], "warn", problem[1]));
    else if (carDataBlocked()) {
      mount(notice,
        banner("The assistant does not see your car's data: sending it to a remote model is "
        + "off. General questions work.", "info", settingsLink("Change")));
    } else clear(notice);
  }

  async function chooseProvider(provider) {
    try {
      // Only the id: the server keeps the model and address already saved, so a
      // redacted display value is never written back.
      const updated = await api.aiSelectProvider(provider);
      if (updated?.provider && updated.provider !== provider) {
        toast(`Saved, but ${providerShort(updated, updated.provider)} is set by the environment`,
          "warn", 0);
      } else toast(`${providerShort(config, provider)} chosen`);
      loadConfig();
    } catch (error) { toast(error.message, "err", 0); }
  }

  /* ---------------------------------------------------------------- turn */

  function bubble(role, text = "") {
    const body = h("div.bubble__body", { text });
    const foot = h("div.sub");
    transcript.querySelector(".empty")?.remove();
    transcript.appendChild(h("div", { class: `bubble bubble--${role}` },
      h("div.bubble__role", { text: role === "user" ? "You" : "Assistant" }), body, foot));
    transcript.scrollTop = transcript.scrollHeight;
    return { body, foot, text: "" };
  }

  // The request as it stands in the form; the preview and Send use the same one.
  async function request() {
    const kind = task.value;
    const body = { message: input.value.trim(), tools: tools.checked,
      conversation_id: conversation };
    if (kind === "compare") {
      const { rows } = await api.dbTable("sessions", { limit: 200, order: "id", dir: "desc" });
      const scans = rows.filter((row) => (row.read_codes === undefined
        ? /^(dtc-all|capture|dump)$/.test(row.command) : row.read_codes));
      if (scans.length < 2) throw new Error("There are not two saved code scans to compare yet.");
      body.b = scans[0].id;
      body.a = scans[1].id;
    }
    if (kind === "pretrip" && lastPretrip.checks) body.checks = lastPretrip.checks;
    return { kind, body };
  }

  on(composer, "submit", async (event) => {
    event.preventDefault();
    if (stream || sendButton.disabled) return;
    if (!input.value.trim()) { toast("Type a question first", "warn"); input.focus(); return; }
    const problem = setupProblem();
    if (problem) { renderNotice(); toast(problem[0], "warn"); return; }
    if (carDataBlocked() && (task.value || tools.checked)) {
      toast("This needs your car's data, and sending that to a remote model is off in Settings.",
        "warn", 8000);
      return;
    }
    sendButton.disabled = true;
    let prepared;
    try { prepared = await request(); }
    catch (error) { toast(error.message, "err"); sendButton.disabled = false; return; }
    if (!ctx.alive()) return;
    const { kind, body } = prepared;
    bubble("user", body.message);
    answer = bubble("assistant");
    mount(answer.body, loadingState("Thinking…"));
    input.value = "";
    task.value = "";
    clear(timeline);
    stopButton.hidden = false;
    stream = postStream(kind ? `/api/ai/tasks/${kind}` : "/api/ai/chat", body, {
      onEvent: handleEvent, onError: fail, onClose: finish,
    });
  });
  on(input, "keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) composer.requestSubmit();
  });

  const nearEnd = () => transcript.scrollHeight - transcript.scrollTop
    - transcript.clientHeight < 80;
  // Follow the text while it grows, unless the user has scrolled up to read.
  function grow(change) {
    const pinned = nearEnd();
    change();
    if (pinned) transcript.scrollTop = transcript.scrollHeight;
  }

  const remark = (node) => grow(() => answer.foot.appendChild(node));
  const note = (text) => remark(h("div", { text }));

  function handleEvent(event, data) {
    if (event === "meta") {
      conversation = data.conversation_id || conversation;
      const used = data.evidence;
      note(used?.session_id
        ? `Based on the codes read on ${whenOf(used.started_at)} (session #${used.session_id})`
        : data.context === "withheld" ? "Answered without your car's data"
          : "No saved code scan was available");
      if (data.conversation_reset) {
        note("The earlier conversation is no longer kept, so this answer starts a new one.");
      }
      if (data.history_withheld) {
        note("Your earlier messages were not sent: they contain car data, and sending that to a "
          + "remote model is off.");
      }
      if (data.key_notice) note(`About your key: ${data.key_notice}.`);
      renderChecked(data.verdict, data.safety_flags || []);
    } else if (event === "token") {
      answer.text += data.text || "";
      frame ||= setTimeout(flush, 16);
    } else if (event === "tool_call") {
      timeline.appendChild(h("div.tool", null, h("span.mono", { text: data.name }), " ",
        h("span.sub.mono", { text: JSON.stringify(data.args || {}) })));
    } else if (event === "tool_result") {
      (timeline.lastElementChild || timeline).appendChild(h("div.tool__result", null,
        h("span.sub", { text: data.summary || "" }), " ", untrustedBadge()));
    } else if (event === "usage") {
      renderMeter(data);
    } else if (event === "warning") {
      if (data.code === "verdict_conflict") {
        remark(banner("This answer sounds more reassuring than the check. Go by "
          + "the check's own result and warnings above, not by the answer.", "warn"));
      } else if (data.code !== "invalid_citations") note(data.message || data.code);
    } else if (event === "error") {
      fail(data);
    } else if (event === "done") {
      if (data.total_tokens !== undefined) renderMeter(data);
      if (data.finish_reason === "length") {
        note("This answer was cut off at the length limit. Ask it to continue, or raise the limit "
          + "in Settings.");
      } else if (data.truncated && !answer.failed) note("This answer is not complete.");
      if (data.invalid_citations?.length) {
        note(`It referred to evidence it was not given (${data.invalid_citations.join(", ")}). `
          + `Check this answer.`);
      }
    }
  }

  // Worked out by this tool, not by the model, so it stands above the answer.
  function renderChecked(result, flags) {
    if (!result && !flags.length) return;
    const [kind, word] = result ? verdictLevel(result.level) : ["warn", "Check these first"];
    const missing = result?.missing || [];
    grow(() => answer.body.before(verdict({ kind, word, eyebrow: "Worked out by this tool, not by the AI",
      reasons: [...new Set([...(result?.reasons || []), ...flags])],
      meta: missing.length ? `Not checked: ${missing.join("; ")}` : null })));
  }

  function flush() {
    clearTimeout(frame);
    frame = null;
    if (!answer) return;
    grow(() => { answer.body.textContent = answer.text; });
  }

  // The failure is shown where the answer would have been, with the way to fix it.
  function fail(error) {
    if (!answer) return;
    const wait = error.detail?.retry_after_s || error.retry_after_s;
    const setup = ["no_key", "no_provider", "key_for_other_address", "endpoint_not_saved",
      "remote_context_not_allowed",
      "local_only"].includes(error.code);
    answer.failed = true;
    answer.foot.appendChild(banner(`${error.message || error.code}${wait ? ` Try again in ${wait} s.` : ""}`,
      setup || error.code === "nothing_to_compare" ? "warn" : "err", setup ? settingsLink()
        : null));
    transcript.scrollTop = transcript.scrollHeight;
  }

  function finish() {
    if (!answer) return;
    flush();
    if (!answer.text) answer.body.textContent = answer.failed ? "No answer."
      : "The model sent an empty answer.";
    announce.textContent = answer.failed ? "The assistant could not answer."
      : "The assistant has answered.";
    answer = null;
    stream = null;
    stopButton.hidden = true;
    sendButton.disabled = false;
    if (!timeline.children.length) mount(timeline, h("p.sub",
      { text: "Nothing was looked up for this answer." }));
  }

  function stop() {
    if (!stream) return;
    stream.close();
    note("Stopped.");
    answer.failed = !answer.text;
    finish();
  }

  function reset() {
    stop();
    conversation = null;
    placeholders();
    input.focus();
  }

  function renderMeter(usage) {
    mount(meter, usage ? h("div", null, keyValues([
      ["Words sent (input tokens)", usage.input_tokens],
        ["Words received (output tokens)", usage.output_tokens],
      ["Estimated cost", typeof usage.usd_estimate === "number"
        ? `$${usage.usd_estimate.toFixed(4)}` : "unknown"],
      ["Requests", usage.requests],
    ]), h("p.sub", { text: "An estimate, not a bill. Unknown means there is no price on file "
      + "for this model." }))
      : emptyState({ icon: "gauge", title: "Nothing used yet",
        hint: "The size and estimated cost of each answer appear here." }));
  }

  async function preview() {
    try {
      const { kind, body } = await request();
      const sent = await api.aiWhatWillBeSent({ ...body, task: kind || null });
      const block = (title, text) => [h("h3", { text: title }), h("pre.code-block", { text })];
      const names = (sent.tools || []).map((item) => item.name
        || item.function?.name).filter(Boolean);
      modal({ title: "What will be sent", content: h("div", null,
        keyValues([
          ["To", `${sent.provider_label || sent.provider || "no provider chosen"}${sent.local ? " (this computer)" : ""}`],
          ["Model", sent.model || "—"], ["VIN", sent.redact_vin ? "hidden" : "included"],
        ], { sans: true }),
        sent.problem ? banner(`This would fail now: ${sent.problem}`, "warn") : null,
        block("Your question", sent.user || "(empty)"),
        block("Car data", sent.context_pack
          || (sent.context_withheld ? "None: sending car data to a remote model is off."
            : "None.")),
        body.checks && sent.context_pack ? h("p.sub", { text: "The verdict in it comes from the "
          + "check you ran on the Dashboard." }) : null,
        sent.history_withheld ? h("p.sub", { text: "The earlier messages are not sent: they "
          + "contain car data." })
          : sent.history_messages ? h("p.sub", { text: `${sent.history_messages} earlier messages `
            + "of this conversation are sent too." }) : null,
        block("Instructions to the model", sent.system || ""),
        sent.messages?.length ? h("details.module", null,
          h("summary", null, h("span", { text: "The exact messages" })),
          h("div.module-body", null, h("pre.code-block", { text: sent.messages
            .map((item) => `[${item.role}]\n${item.content}`).join("\n\n") }))) : null,
        h("p.sub", { text: body.tools
          ? `It may also look things up while answering, using ${names.length} read-only tools: `
          + `${names.join(", ")}.`
          : "It cannot look anything else up: that option is off." })) });
    } catch (error) { toast(error.message, "err"); }
  }

  placeholders();
  loadConfig();
  const ask = ctx.params.get("ask");
  if (ask) fill(ask, ctx.params.get("task") || "");

  return { dispose() { clearTimeout(frame); stream?.close(); } };
}
