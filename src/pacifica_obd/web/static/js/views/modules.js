// Modules & codes (#/modules): find the car's control modules, read their trouble
// codes and identity, and list what the bundled data knows. Reads only: there is no
// way to clear a code here.

import { h, mount, on } from "../dom.js";
import {
  banner, card, cardBody, codesLabel, pill, readPill, emptyState, errorState, toast, dataTable,
  dtcList, dtcStatePill, isCounted, isPast, field, select, checkbox, progressBar, cellWithCopy,
  untrustedBadge, tonePill, feed, feedRow,
} from "../components.js";
import { clockOf, countText, escapeControls, readText } from "../format.js";
import { cancelScan, runScan, scans, subscribe } from "../scans.js";
import { busLabel, busOptions, didLabel, loadModuleMap, moduleNamer } from "../vehicle.js";

export function render(root, ctx) {
  // The scan and its results live in scans.js: they outlast this screen, and the check
  // on the Dashboard fills the same list. A running scan shows its own settings.
  const state = scans;
  const given = (scans.running?.kind === "scan" && scans.running.options) || {};
  const filter = { text: "", bus: "", codes: "", faulty: false };
  let nameOf = (bus, id) => `Module ${id}`;

  const control = (node) => node.querySelector("select, input");
  const busField = select({ label: "Network", 
    value: given.bus || ctx.params.get("bus") || "both",
    options: busOptions({ both: true }) });
  const startField = field({ label: "First address", value: given.start || "700", mono: true });
  const endField = field({ label: "Last address", value: given.end || "7FF", mono: true });
  const timeoutField = field({ label: "Wait per address (ms)",
    value: String(given.timeout_ms || 100), mono: true,
    type: "number", min: 1, max: 65535 });
  const identifyBox = checkbox({ label: "Also ask each module for its VIN and part number",
    checked: Boolean(given.identify) });
  const progress = progressBar();
  const progressText = h("p.sub");
  const progressBox = h("div.stack", { hidden: true }, progress, progressText);
  const log = feed({ placeholder: "The steps of a scan appear here." });

  const action = (text, steps) => h("button.btn", { type: "button", text,
    onClick: () => run(steps) });
  const buttons = [
    // Reading codes searches for the modules too. A search of its own would only add
    // minutes, so it is made just for the VIN and part number it can ask for.
    h("button.btn.btn--primary", { type: "button", text: "Scan everything", onClick: () =>
      run([...(control(identifyBox).checked ? ["modules"] : []), "codes", "identity"]) }),
    action("Find modules", ["modules"]), action("Read trouble codes", ["codes"]),
    action("Read part numbers", ["identity"]),
  ];
  const cancelButton = h("button.btn.btn--danger", { type: "button", id: "scan-cancel",
    text: "Cancel",
    disabled: true, onClick: cancelScan });

  const filterText = field({ label: "Find", placeholder: "Name, code or address" });
  const filterBus = select({ label: "Network", value: "",
    options: [{ value: "", label: "All" }, ...busOptions()] });
  const filterCodes = select({ label: "Code read", value: "", options: [
    { value: "", label: "Any" }, { value: "ok", label: "Read" },
    { value: "failed", label: "Could not be read" }, { value: "not_read", label: "Not read" }] });
  const filterFaulty = checkbox({ label: "Only modules with codes" });

  const summary = h("span.sub", { id: "mod-summary" });
  const notice = h("div.stack");
  const tree = h("div", { id: "module-tree" });
  const flatCard = card({ title: "All codes in one list", flush: true });
  const mapCard = card({ title: "Known modules (works without a car)", meta:
    "Every module this tool knows for the Pacifica. Your car has only some of them.",
    actions: h("button.btn.btn--sm", { type: "button", text: "Show the list",
      onClick: showMap }) });
  cardBody(mapCard).hidden = true;

  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Modules & codes" }),
      h("div.sub", { text: "Your car has dozens of small computers (modules). Find them and read "
        + "the trouble codes (DTCs) each one has stored. Nothing is cleared or changed. Scanning "
        + "both networks takes several minutes; you can use other screens meanwhile." }))),
    card({ title: "Scan the car", body: h("div.stack", null,
      h("div.row", null, busField, buttons, cancelButton),
      h("details.module", null,
        h("summary", null, h("span", { text: "Address range and timing" })),
        h("div.module-body", null, h("div.row", null, startField, endField, timeoutField,
          identifyBox))),
      progressBox, log) }),
    card({ title: "Modules", actions: summary, body: h("div.stack", null,
      h("div.row", null, filterText, filterBus, filterCodes, filterFaulty), notice, tree) }),
    flatCard, mapCard);

  /* ------------------------------------------------------------- actions */

  function run(steps) {
    return runScan(steps, { bus: control(busField).value, start: control(startField).value,
      end: control(endField).value, timeout_ms: Number(control(timeoutField).value) || 100,
      identify: control(identifyBox).checked });
  }

  function showProgress() {
    if (!scans.running) return;
    progress.update(scans.running.fraction);
    progressText.textContent = scans.running.kind === "check"
      ? `Pre-trip check: ${scans.running.text}` : scans.running.text;
  }

  // The state of the scan; the check on the Dashboard counts too, as it fills this list.
  function renderScan() {
    const busy = Boolean(scans.running);
    for (const button of buttons) button.disabled = busy;
    cancelButton.disabled = !busy;
    progressBox.hidden = !busy;
    showProgress();
    if (scans.log.length) {
      mount(log);
      for (const line of scans.log) feedRow(log, line.text, line.status, line.at);
    }
    if (scans.scanError) {
      const { error, steps, options } = scans.scanError;
      log.appendChild(errorState(error, { onRetry: () => runScan(steps, options) }));
    }
    log.scrollTop = log.scrollHeight;
  }

  async function showMap(event) {
    event.currentTarget.disabled = true;
    const body = cardBody(mapCard);
    body.hidden = false;
    try {
      const map = await loadModuleMap();
      const table = (rows, name) => dataTable({
        columns: [
          { label: "Module", render: (row) => row[name] || row.ecu },
          { key: "ecu", label: "Short name", mono: true },
          { key: "request", label: "Request ID", mono: true },
          { key: "response", label: "Response ID", mono: true },
          { label: "Fitted to", render: (row) => (row.powertrain === "phev" ? "Plug-in hybrid only"
            : "All") },
        ],
        rows, empty: "None",
      });
      mount(body, Object.entries(map.bundled || {}).sort().map(([bus, rows]) =>
        h("div", null, h("h3", { text: `${busLabel(bus)} · ${rows.length}` }),
          table(rows, "module"))),
        map.external ? h("div", null, h("h3", { text: `From ${map.external.path}` }),
          table(map.external.modules, "name")) : null);
    } catch (error) {
      mount(body, errorState(error));
      event.target.disabled = false;
    }
  }

  /* ------------------------------------------------------------- results */

  function merged() {
    const rows = new Map();
    const row = (record, bus, id) => {
      const where = record.bus || bus;
      const key = `${where}:${id}`;
      if (!rows.has(key)) {
        rows.set(key, { bus: where, id, response: null, status: "not_read", dtcs: [],
          identity: [] });
      }
      const target = rows.get(key);
      target.response ||= record.response_id || null;
      return target;
    };
    for (const record of state.modules?.rows || []) {
      const target = row(record, state.modules.bus, record.request_id);
      target.vin = record.vin;
      target.part = record.part_number;
    }
    for (const record of state.codes?.rows || []) {
      const target = row(record, record.bus, record.request_id);
      target.at = record.at;
      target.status = record.status || "not_read";
      target.dtcs = target.status === "ok" ? record.dtcs || [] : [];
    }
    for (const record of state.identity?.rows || []) {
      row(record, state.identity.bus, record.module || record.request_id).identity.push(record);
    }
    return [...rows.values()].sort((a, b) => a.bus.localeCompare(b.bus)
      || a.id.localeCompare(b.id));
  }

  const count = (row) => row.dtcs.filter(isCounted).length;

  function matches(row) {
    if (filter.bus && row.bus !== filter.bus) return false;
    if (filter.codes === "failed" && (row.status === "ok"
      || row.status === "not_read")) return false;
    if ((filter.codes === "ok" || filter.codes === "not_read")
      && row.status !== filter.codes) return false;
    if (filter.faulty && !row.dtcs.some((d) => isCounted(d) || isPast(d))) return false;
    if (!filter.text) return true;
    return [nameOf(row.bus, row.id), row.id, row.response, row.vin, row.part,
      ...row.dtcs.map((d) => `${d.code} ${d.description || ""}`),
      ...row.identity.map((rec) => `${rec.did} ${rec.name || ""} ${rec.ascii || ""}`)]
      .join(" ").toLowerCase().includes(filter.text);
  }

  // Three different facts that must never look alike: no codes, not asked, no answer.
  function codesPill(row) {
    if (row.status === "not_read") return pill("Codes not read", "not_read");
    if (row.status !== "ok") return pill("Could not read codes", row.status);
    return tonePill(...codesLabel(row.dtcs));
  }

  function renderResults() {
    const rows = merged();
    const visible = rows.filter(matches);
    summary.textContent = !rows.length ? "Nothing scanned yet"
      : [visible.length === rows.length ? countText(rows.length, "module")
      : `${visible.length} of ${rows.length} modules`,
        state.codes ? `codes read at ${clockOf(state.codes.at)}` : "codes not read",
        state.partial && !state.running ? "INCOMPLETE" : null].filter(Boolean).join(" · ");
    mount(notice, state.unconfirmed && rows.length ? banner("The adapter was "
      + "reconnected, or the car did not say which one it is, so it is not certain that all of "
      + "this is from the same car. Scan it again.",
      "warn") : null);
    renderFlat(visible, rows.length);
    if (!rows.length) {
      mount(tree, state.silent ? emptyState({ icon: "layers", title: "No module answered",
        hint: "Turn the ignition on, check that the adapter is pushed in, then scan again. This "
          + "does not mean that the car has no codes." })
        : emptyState({ icon: "layers", title: "No modules scanned yet",
          hint: "Connect to the car with the ignition on, then press Scan everything." }));
      return;
    }
    const open = new Set([...tree.querySelectorAll("details[open]")].map((node) => node.dataset.key));
    const first = !tree.querySelector("details");
    mount(tree, visible.length ? null : h("p.sub", { text: "No module matches the filter." }),
      ["can-c", "can-ihs"].map((bus) => {
        const group = visible.filter((row) => row.bus === bus);
        return group.length ? h("div", null, h("h3",
          { text: `${busLabel(bus)} · ${group.length}` }),
          group.map((row) => moduleNode(row, first ? count(row) > 0
            : open.has(`${row.bus}:${row.id}`)))) : null;
      }));
  }

  // Left over from an earlier scan, because the newest one did not get to this module.
  const older = (row) => row.at && row.at < state.codes.at;

  function moduleNode(row, open) {
    const explain = (d) => h("a", { text: "Explain",
      title: "Put a question about this code in the assistant",
      href: `#/assistant?${new URLSearchParams({ task: "diagnose",
        ask: `Explain trouble code ${d.code} in the ${nameOf(row.bus, row.id)} in plain words.` })}` });
    return h("details.module", { open, dataset: { key: `${row.bus}:${row.id}` } },
      h("summary", null, h("strong", { text: nameOf(row.bus, row.id) }),
        h("span.sub.mono", { text: `${row.id} → ${row.response || "?"}`,
          title: "request ID → response ID" }),
        codesPill(row),
        older(row) ? h("span.sub", { text: `read earlier, at ${clockOf(row.at)}` }) : null),
      h("div.module-body", null,
        row.vin || row.part ? h("p.sub", { text: [row.vin ? `VIN ${escapeControls(row.vin)}` : null,
          row.part ? `part ${escapeControls(row.part)}` : null].filter(Boolean).join(" · ") })
            : null,
        row.dtcs.length ? dtcList(row.dtcs, { actions: explain })
          : h("p.sub", { text: row.status === "ok"
          ? "This module answered and has no trouble codes."
            : row.status === "not_read"
            ? "This module's codes have not been read. Press Read trouble codes."
              : `This module's codes could not be read (${readText(row.status).toLowerCase()}), `
              + `so it may have some.` }),
        row.identity.length ? h("div", null, h("h3", { text: "Identity" }), dataTable({
          columns: [
            { label: "What", render: (rec) => rec.name || didLabel(rec.did) },
            { key: "did", label: "DID", mono: true },
            { label: "Value", render: (rec) => (rec.ascii ? h("span", null,
              h("span.mono", { text: escapeControls(rec.ascii) }), " ", untrustedBadge()) : "—") },
            { label: "Hex", render: (rec) => (rec.hex ? cellWithCopy(rec.hex) : "—") },
            { label: "Result", render: (rec) => readPill(rec.status) },
          ],
          rows: row.identity,
        })) : null));
  }

  function renderFlat(rows, scanned) {
    const codes = rows.flatMap((row) => row.dtcs.map((d) => ({ ...d, row })));
    codes.sort((a, b) => Number(isCounted(b)) - Number(isCounted(a)));
    const read = rows.filter((row) => row.status === "ok").length;
    mount(cardBody(flatCard), codes.length ? dataTable({
      columns: [
        { label: "Module", render: (d) => nameOf(d.row.bus, d.row.id) },
        { key: "code", label: "Code", mono: true },
        { label: "What it means", render: (d) => d.description || "No description for this code" },
        { label: "State", render: dtcStatePill },
      ],
      rows: codes,
      rowClass: (d) => (d.state === "active" ? "row--crit" : isCounted(d) ? "row--warn" : ""),
    }) : read ? emptyState({ icon: "check", title: "No trouble codes",
      hint: `${read} of the ${rows.length} modules shown were read, and none of those has a code.` })
      : emptyState({ icon: "table", title: "Codes not read yet",
        hint: scanned ? "Press Read trouble codes to ask these modules."
          : "Scan the car first." }));
  }

  /* -------------------------------------------------------------- wiring */

  on(control(filterText), "input",
    (event) => { filter.text = event.target.value.trim().toLowerCase(); renderResults(); });
  on(control(filterBus), "change",
    (event) => { filter.bus = event.target.value; renderResults(); });
  on(control(filterCodes), "change",
    (event) => { filter.codes = event.target.value; renderResults(); });
  on(control(filterFaulty), "change",
    (event) => { filter.faulty = event.target.checked; renderResults(); });

  const unsubscribe = subscribe((what) => {
    if (what === "progress") { showProgress(); return; }
    renderScan();
    renderResults();
  });
  renderScan();
  renderResults();
  moduleNamer().then((lookup) => { nameOf = lookup; if (ctx.alive()) renderResults(); });
  if (ctx.params.has("auto")) toast("Press Scan everything to start; a link cannot start a scan.",
    "info");

  return { dispose: unsubscribe };
}
