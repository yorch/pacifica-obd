// Value / status formatting helpers.
//
// Status is never conveyed by colour alone: every helper returns a class *and*
// text, and the pill text is always the machine status string the CLI emits.

const STATUS_CLASS = {
  ok: "pill--ok",
  unlocked: "pill--ok",
  resolved: "pill--ok",
  ready: "pill--ok",
  complete: "pill--ok",
  confirmed: "pill--crit",
  testfailed: "pill--crit",
  warninglamp: "pill--crit",
  negative: "pill--crit",
  rejected: "pill--crit",
  wrong_responder: "pill--crit",
  malformed: "pill--warn",
  unexpected: "pill--warn",
  no_response: "pill--idle",
  pending: "pill--warn",
  ambiguous: "pill--warn",
  unmapped: "pill--idle",
  partial: "pill--warn",
  cancelled: "pill--warn",
  vin_mismatch: "pill--warn",
  session_lapsed: "pill--warn",
  not_sent: "pill--warn",
  active: "pill--crit",
  history: "pill--idle",
  not_tested: "pill--idle",
  not_read: "pill--idle",
  not_supported: "pill--idle",
  stored: "pill--crit",
  permanent: "pill--crit",
};

// The semantic ramps, as a pass-through for callers that already know the tone.
const RAMP_CLASS = {
  ok: "pill--ok", info: "pill--info", warn: "pill--warn", crit: "pill--crit",
  danger: "pill--crit", idle: "pill--idle", untested: "pill--untested",
  ghost: "pill--ghost",
};

export function statusClass(status) {
  if (!status) return "pill--idle";
  const key = String(status).toLowerCase();
  return STATUS_CLASS[key] || RAMP_CLASS[key] || "pill--idle";
}

export function rowClass(status) {
  const cls = statusClass(status);
  if (cls === "pill--crit") return "row--crit";
  if (cls === "pill--warn") return "row--warn";
  if (cls === "pill--ok") return "row--ok";
  return "";
}

export function valueText(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "object") {
    if ("value" in value) return `${valueText(value.value)}${value.unit ? " " + value.unit : ""}`;
    return JSON.stringify(value);
  }
  if (typeof value === "number") {
    if (Number.isInteger(value)) return String(value);
    return String(Math.round(value * 100) / 100);
  }
  return String(value);
}

// How a read ended, in words. The machine status stays in the pill's tooltip.
const READ_TEXT = {
  ok: "Read", no_response: "No answer", negative: "Refused", not_read: "Not read",
  not_supported: "Not supported", cancelled: "Stopped", error: "Failed",
};

export function readText(status) {
  return READ_TEXT[status] || String(status || "Not read").replace(/_/g, " ");
}

// What the serial layer says when the cable is pulled, for people.
const ADAPTER_LOST = /serial (read|write) failed|stopped responding|disconnected|Errno/i;
export const ADAPTER_LOST_TEXT = "The adapter was unplugged or stopped answering. "
  + "Check the plug at the car and at this computer, then try again.";

export function isAdapterLost(problem) {
  return ADAPTER_LOST.test(problem?.message ?? String(problem ?? ""));
}

// An error, or the server's own text about one, in plain words where there are any.
export function plainError(problem) {
  return isAdapterLost(problem) ? ADAPTER_LOST_TEXT : problem?.message ?? String(problem);
}

// The server passes unit names through from its libraries ("degC", "percent").
const UNIT_TEXT = {
  degc: "°C", degree_celsius: "°C", celsius: "°C", "|c": "°C", degf: "°F",
  percent: "%", revolutions_per_minute: "rpm", kph: "km/h", kilometer_per_hour: "km/h",
  "kilometer / hour": "km/h", volt: "V", volts: "V", ampere: "A", kilopascal: "kPa",
  grams_per_second: "g/s", gps: "g/s", second: "s", minute: "min", kilometer: "km",
  "km/h": "km/h", km: "km", degree: "°", liters_per_hour: "L/h", count: "",
};

export function unitText(unit) {
  if (unit === null || unit === undefined) return "";
  const known = UNIT_TEXT[String(unit).toLowerCase()];
  return known === undefined ? String(unit) : known;
}

// Miles and Fahrenheit, if chosen in Settings. Only what a screen shows is converted:
// the server and the database stay metric.
const UNITS_KEY = "pacifica-obd.units";
const US_UNITS = {
  "°C": ["°F", (value) => value * 9 / 5 + 32],
  "km/h": ["mph", (value) => value / 1.609344],
  km: ["mi", (value) => value / 1.609344],
};
let units = "metric";
try { if (localStorage.getItem(UNITS_KEY) === "us") units = "us"; } catch { /* no storage */ }

// Read once per page: another tab must not change the unit under a running chart.
export const unitChoice = () => units;

export function setUnitChoice(choice) {
  units = choice === "us" ? "us" : "metric";
  localStorage.setItem(UNITS_KEY, units);
}

// A value of the server in the units to show: {value, unit}.
export function measured(value, unit) {
  const name = unitText(unit);
  const to = units === "us" ? US_UNITS[name] : null;
  if (!to) return { value, unit: name };
  return { value: typeof value === "number" ? Math.round(to[1](value) * 100) / 100 : value,
           unit: to[0] };
}

export function measuredText(value, unit) {
  const shown = measured(value, unit);
  return `${valueText(shown.value)} ${shown.unit}`.trim();
}

export function unitOf(value) {
  if (value && typeof value === "object" && "unit" in value) return value.unit || "";
  return "";
}

export function numberText(value, digits = 1) {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  if (Math.abs(n) >= 1000) return n.toFixed(0);
  if (Number.isInteger(n)) return String(n);
  return n.toFixed(digits);
}

export function timeOf(ts) {
  if (!ts) return "—";
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts);
  return date.toLocaleTimeString([], { hour12: false });
}

export function dateTimeOf(ts) {
  if (!ts) return "—";
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts);
  return date.toLocaleString([], { hour12: false });
}

// For "read at …" next to a result: only the time today, with the date otherwise.
export function clockOf(ts) {
  const date = new Date(ts);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit" })
    : whenOf(ts);
}

// Date and minute: enough to tell two sessions apart in a list.
export function whenOf(ts) {
  if (!ts) return "—";
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts);
  return date.toLocaleString([], { hour12: false, year: "numeric", month: "short",
                                   day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const COMMAND_TEXT = {
  check: "Pre-trip check",
  watch: "Live recording", monitor: "Module recording", "dtc-all": "Code scan",
  modules: "Module search", capture: "Full capture", dump: "Report", pids: "Value list",
  dtc: "Engine codes", readiness: "Readiness", freeze: "Freeze frame", scan: "Quick scan",
  "battery-read": "Battery read", "battery-sweep": "Battery search",
  "repair-scan": "Repair scan", "clear-codes": "Codes cleared",
  "clear-codes-preview": "Codes reviewed before clearing", "module-info": "Module identity", "read-did": "Identifier read",
};

export function countText(count, one, many = `${one}s`) {
  return `${count} ${count === 1 ? one : many}`;
}

export function commandText(command) { return COMMAND_TEXT[command]
  || String(command || "session"); }

export function sessionLabel(row) {
  return `${whenOf(row.started_at || row.ts)} · ${commandText(row.command)} (#${row.id})`;
}

// Escape-free by construction: this only ever builds text nodes, and callers use
// it for labels, never for markup.
export function truncate(text, max = 60) {
  const s = text === null || text === undefined ? "" : String(text);
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

// Escape control characters so bus ASCII cannot smuggle terminal controls into
// the page; returns a plain string.
export function escapeControls(text) {
  if (text === null || text === undefined) return "";
  return String(text).replace(/[\u0000-\u001f\u007f]/g, (ch) => {
    const code = ch.charCodeAt(0).toString(16).padStart(2, "0");
    return `\\x${code}`;
  });
}

export function seriesColorValue(index) {
  // Resolved (not `var(...)`) because uPlot draws onto a canvas, which cannot
  // resolve custom properties. Callers must not hardcode a palette: `currentColor`
  // is the only fallback, and the consistency test guarantees every `--series-N`
  // is defined in both themes.
  const value = getComputedStyle(document.documentElement)
    .getPropertyValue(`--series-${(index % 8) + 1}`).trim();
  return value || "currentColor";
}
