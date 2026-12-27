// Database (#/db): everything the tool has saved, with filters, details, CSV export and
// a chart of a stored value. Read-only: the server opens SQLite `mode=ro`.

import { h, mount, on, download } from "../dom.js";
import { api, rawResponse, query } from "../api.js";
import { noteParams } from "../router.js";
import {
  card, pill, emptyState, errorState, toast, banner, dataTable, field, select, tabs, drawer, icon,
  keyValues, loadingState,
} from "../components.js";
import { commandText, dateTimeOf, truncate } from "../format.js";
import { TimeSeriesChart } from "../charts.js";

const TABLE_TEXT = { vehicles: "Cars", sessions: "Sessions", events: "Activity", modules: "Modules",
                     dtcs: "Trouble codes", readings: "Readings", samples: "Live samples" };

const FILTERS = {
  vehicles: [["q", "Search"]],
  sessions: [["command", "Command"], ["status", "Status"], ["vin", "VIN"], ["from", "From"],
    ["to", "To"]],
  events: [["session_id", "Session"], ["kind", "Kind"], ["name", "Name"], ["from", "From"],
    ["to", "To"]],
  modules: [["session_id", "Session"], ["request_id", "Request ID"], ["bus", "Network"],
    ["vin", "VIN"]],
  dtcs: [["code", "Code"], ["module", "Module"], ["session_id", "Session"], ["vin", "VIN"],
    ["from", "From"], ["to", "To"]],
  readings: [["module", "Module"], ["did", "DID"], ["name", "Name"], ["session_id", "Session"],
    ["vin", "VIN"]],
  samples: [["name", "Name"], ["module", "Module"], ["did", "DID"], ["session_id", "Session"],
    ["from", "From"], ["to", "To"]],
};
const IS_TIME = /(^|_)(at|seen|ts)$/;
const IS_CODE = /(^|_)(id|vin|did|code|bus|module|hex|raw|type)$/;
const LONG = 60;

export async function render(root, ctx) {
  const known = Object.keys(FILTERS);
  const asked = ctx.params.get("table");
  const state = { table: known.includes(asked) ? asked : "sessions", filters: {}, limit: 50,
    offset: 0,
                  order: null, dir: "desc", rows: [], columns: null, total: 0 };
  const session = ctx.params.get("session_id");
  if (session && FILTERS[state.table].some(([key]) => key === "session_id")) state.filters.session_id = session;
  let highlight = ctx.params.get("highlight");
  let loadSeq = 0;
  const charts = [];

  const path = h("div.sub", { text: "Everything that was saved on this computer." });
  const tabsHolder = h("div");
  const filtersHolder = h("div.row");
  const grid = h("div", { id: "db-grid" });
  const pager = h("div.pager");
  const panel = h("div", null, h("div", { class: "pad-t" }, filtersHolder), grid, pager);
  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Database" }), path),
      h("div.row", null, h("button.btn", { type: "button", text: "Export CSV",
        onClick: exportCsv }),
        h("button.btn", { type: "button", text: "Refresh", onClick: start }))),
    card({ title: "Saved data", flush: true, body: h("div", null, tabsHolder, panel) }));

  async function start() {
    let schema;
    try { schema = await api.dbSchema(); } catch (error) {
      if (ctx.alive()) mount(grid, errorState(error, { onRetry: start }));
      return;
    }
    if (!ctx.alive()) return;
    path.textContent = `Everything that was saved on this computer: ${schema.db_path}`;
    if (!schema.available) {
      mount(tabsHolder);
      mount(filtersHolder);
      mount(pager);
      mount(grid, emptyState({ icon: "layers", title: "Nothing saved yet",
        hint: "Scans and recordings appear here after the first one. Saving is off when the "
          + "server was started with PACIFICA_OBD_NO_LOG=1." }));
      return;
    }
    mount(tabsHolder, tabs({ label: "Tables", active: state.table, panel,
      items: schema.tables.filter((table) => known.includes(table.name)).map((table) => ({
        key: table.name, label: TABLE_TEXT[table.name], count: table.rows })),
      onSelect(table) {
        Object.assign(state, { table, offset: 0, order: null, dir: "desc", filters: {} });
        highlight = null;
        noteParams("/db", { table });
        renderFilters();
        load();
      } }));
    renderFilters();
    await load();
  }

  function renderFilters() {
    const inputs = FILTERS[state.table].map(([key, label]) => {
      const isTime = key === "from" || key === "to";
      const node = field({ label, mono: IS_CODE.test(key), value: state.filters[key] || "",
        placeholder: isTime ? "2025-01-31" : "" });
      // `change` fires for Enter too, so one listener is one load.
      on(node.querySelector("input"), "change", (event) => {
        state.filters[key] = event.target.value.trim();
        state.offset = 0;
        load();
      });
      return node;
    });
    const rows = select({ label: "Rows per page", value: String(state.limit),
      options: [25, 50, 100, 250].map((n) => ({ value: String(n), label: String(n) })) });
    on(rows.querySelector("select"), "change", (event) => {
      state.limit = Number(event.target.value);
      state.offset = 0;
      load();
    });
    mount(filtersHolder, inputs, rows, h("button.btn.btn--ghost",
      { type: "button", text: "Clear filters",
      onClick: () => { state.filters = {}; state.offset = 0; renderFilters(); load(); } }));
  }

  async function load() {
    const seq = (loadSeq += 1);
    mount(grid, loadingState("Loading…", { panel: true }));
    mount(pager);
    try {
      const payload = await api.dbTable(state.table, { ...state.filters, limit: state.limit,
        offset: state.offset, order: state.order || undefined, dir: state.dir });
      if (seq !== loadSeq || !ctx.alive()) return;   // a newer choice owns the grid
      Object.assign(state, { rows: payload.rows, total: payload.total, columns: payload.columns });
      renderGrid();
      renderPager();
    } catch (error) {
      if (seq === loadSeq && ctx.alive()) mount(grid, errorState(error, { onRetry: load }));
    }
  }

  function renderGrid() {
    if (!state.rows.length) {
      const filtered = Object.values(state.filters).some(Boolean);
      mount(grid, emptyState({ icon: "layers", title: filtered ? "Nothing matches"
        : "Nothing here yet",
        hint: filtered ? "Change or clear the filters above."
          : "Scans and recordings fill this table." }));
      return;
    }
    const columns = (state.columns || Object.keys(state.rows[0])).map((name) => ({
      key: name, label: headerOf(name), mono: IS_CODE.test(name),
        num: /^(id|session_id)$/.test(name),
      render: (row) => cell(name, row), sortable: true, sorted: state.order === name ? state.dir
        : null,
      onSort: () => {
        state.dir = state.order === name && state.dir === "desc" ? "asc" : "desc";
        state.order = name;
        state.offset = 0;
        load();
      },
    }));
    if (state.table === "samples") {
      columns.push({ label: "", render: (row) => h("button.btn.btn--sm",
        { type: "button", text: "Chart",
        onClick: () => showSeries(row) }) });
    }
    const marked = (row) => highlight !== null && String(row.id) === highlight;
    mount(grid, dataTable({ columns, rows: state.rows, onRowClick: showRow,
      rowClass: (row) => (marked(row) ? "row--info" : "") }));
    const index = state.rows.findIndex(marked);
    if (index >= 0) grid.querySelectorAll("tbody tr")[index].scrollIntoView({ block: "center" });
  }

  function headerOf(name) {
    return name.split("_").map((word, index) => (/^(vin|id|did|ecu)$/.test(word)
      ? word.toUpperCase()
      : index ? word : word.charAt(0).toUpperCase() + word.slice(1))).join(" ");
  }

  function cell(name, row) {
    const value = row[name];
    if (value === null || value === undefined || value === "") return "—";
    if (IS_TIME.test(name)) return dateTimeOf(value);
    if (name === "command") return h("span", { text: commandText(value), title: String(value) });
    // A code's own status is a hex byte; its meaning is in the state column.
    if (name === "status" && state.table !== "dtcs") return pill(value, value);
    const text = String(value);
    return text.length > LONG ? h("span.mono", { text: truncate(text, LONG), title: text }) : text;
  }

  function renderPager() {
    const to = Math.min(state.offset + state.limit, state.total);
    const move = (by) => { state.offset = Math.max(0, state.offset + by); load(); };
    mount(pager, h("span",
      { role: "status", text: `${state.offset + (state.total ? 1 : 0)}–${to} of ${state.total}` }),
      h("button.btn.btn--sm", { type: "button", disabled: state.offset <= 0,
        onClick: () => move(-state.limit) },
        icon("chevron-left", { size: 13 }), h("span", { text: "Previous" })),
      h("button.btn.btn--sm", { type: "button", disabled: to >= state.total,
        onClick: () => move(state.limit) },
        h("span", { text: "Next" }), icon("chevron-right", { size: 13 })));
  }

  /* -------------------------------------------------------------- details */

  function showRow(row) {
    const table = state.table;
    const more = h("div.stack");
    drawer({ title: row.id === undefined ? TABLE_TEXT[table] : `${TABLE_TEXT[table]} #${row.id}`,
      content: h("div.stack", null, keyValues(Object.entries(row).map(([key, value]) =>
        [headerOf(key), IS_TIME.test(key) ? dateTimeOf(value) : value === null ? "—"
          : String(value)])), more) });
    if (table === "sessions") sessionDetails(row, more);
    if (table === "vehicles" && row.vin) {
      fill(more, api.dbVehicleSummary(row.vin), ({ counts = {} }) => [h("h3",
        { text: "Saved for this car" }),
        keyValues(Object.entries(counts).map(([key, count]) => [TABLE_TEXT[key] || headerOf(key),
          String(count)]))]);
    }
  }

  function sessionDetails(row, box) {
    fill(box, api.dbSession(row.id), ({ rows = {} }) => {
      const parts = Object.entries(rows).filter(([, list]) => list.length);
      const replay = parts.some(([name]) => name === "samples");
      return [h("h3", { text: "Saved in this session" }),
        replay ? h("div.row", null, h("a.btn.btn--sm",
          { href: `#/live?replay=${row.id}`, text: "Replay in Live" })) : null,
        parts.length ? null : banner("Nothing was saved in it.", "info"),
        ...parts.map(([name, list]) => h("details.module", null,
          h("summary", null,
            h("span", { text: `${TABLE_TEXT[name] || headerOf(name)} (${list.length})` })),
          h("div.module-body", null, h("pre.json", { text: JSON.stringify(list.slice(0, 50), null,
            2) }))))];
    });
  }

  async function fill(box, call, view) {
    mount(box, loadingState("Loading…"));
    try { mount(box, view(await call)); } catch (error) { mount(box, errorState(error)); }
  }

  async function showSeries(row) {
    const holder = h("div.stack", null, loadingState("Loading the stored values…"));
    drawer({ title: row.name || row.did || "Stored values", content: holder });
    try {
      const { series } = await api.dbSeries({ vin: row.vin, module: row.module, did: row.did,
        session_id: row.session_id, max_points: 2000 });
      if (!series.length) {
        mount(holder, emptyState({ icon: "activity", title: "No numbers to chart",
          hint: "This value was saved as text." }));
        return;
      }
      mount(holder);
      for (const one of series.slice(0, 6)) {
        const box = h("div.chart-holder");
        holder.appendChild(h("div", null,
          h("h3", { text: `${one.name || one.id}${one.unit ? ` (${one.unit})` : ""}` }),
          box, one.downsampled
            ? h("p.sub", { text: `Shortened from ${one.raw_count} points for drawing.` }) : null));
        const chart = new TimeSeriesChart(box, { height: 200 });
        chart.setSeries([{ key: one.id, label: one.name || one.id, unit: one.unit }]);
        chart.setRows({ xs: one.points.map(([t]) => t),
          series: [{ values: one.points.map(([, v]) => v) }] });
        charts.push(chart);
      }
    } catch (error) { mount(holder, errorState(error)); }
  }

  async function exportCsv() {
    try {
      const response = await rawResponse(`/api/db/csv${query({ table: state.table, ...state.filters })}`);
      download(`pacifica-${state.table}.csv`, await response.text(), "text/csv");
    } catch (error) { toast(error.message, "err", 0); }
  }

  await start();
  return {
    dispose() { for (const chart of charts) chart.destroy(); },
    resize() { for (const chart of charts) chart.resize(); },
  };
}
