// What the numbers mean, in words: modules, live values, buses, identifiers.
//
// The screens a car owner uses show these words first and keep the technical name
// beside them, so this is the one place that wording lives.

import { api } from "./api.js";
import { measured } from "./format.js";

/* ----------------------------------------------------------------- buses */

const BUS_LABEL = { "can-c": "Main (CAN-C)", "can-ihs": "Comfort (CAN-IHS)",
                    both: "Both networks", obd: "Engine (generic)" };

export function busLabel(bus) { return BUS_LABEL[bus] || String(bus || "—"); }

export function busOptions({ both = false } = {}) {
  return (both ? ["both", "can-c", "can-ihs"] : ["can-c", "can-ihs"])
    .map((value) => ({ value, label: busLabel(value) }));
}

// The default bus from Settings, for a screen whose picker needs one bus.
export function defaultBus(ctx, { both = false } = {}) {
  const bus = ctx.status?.status?.bus;
  if (bus === "can-ihs" || (both && bus === "both")) return bus;
  return "can-c";
}

/* --------------------------------------------------------------- modules */

// Only where the dataset's own name would not help an owner.
const PLAIN_MODULE = {
  "7E0": "Engine computer", "7E1": "Transmission computer",
  "7E2": "Hybrid control computer", "7E7": "Hybrid battery computer",
  "744": "Airbag system", "747": "Brakes (ABS)", "75A": "Power steering",
};

let ecuCache = null;
let mapCache = null;

// Offline data, so one load per page is enough. A failure is not cached.
export function loadEcus() {
  ecuCache ||= api.ecus().then((payload) => payload.ecus)
    .catch((error) => { ecuCache = null; throw error; });
  return ecuCache;
}

export function loadModuleMap() {
  mapCache ||= api.moduleMap().catch((error) => { mapCache = null; throw error; });
  return mapCache;
}

// A `(bus, requestId) -> name` lookup; never fails, so a screen renders without it.
export async function moduleNamer() {
  const names = new Map();
  try {
    const map = await loadModuleMap();
    for (const [bus, rows] of Object.entries(map.bundled || {})) {
      for (const row of rows) names.set(`${bus}:${row.request}`, row.module);
    }
  } catch { /* the request id alone is still correct */ }
  return (bus, id) => PLAIN_MODULE[id] || names.get(`${bus}:${id}`) || `Module ${id}`;
}

// The two addresses only a plug-in hybrid answers on.
export function powertrainOf(result) {
  if (result?.powertrain) return result.powertrain;
  const hybrid = (result?.modules || []).some((m) => ["7E2", "7E7"].includes(m.request_id));
  return hybrid ? "phev" : null;
}

export function powertrainText(value) {
  return { phev: "Plug-in hybrid", hybrid: "Hybrid", gas: "Gas" }[value] || value || null;
}

/* ----------------------------------------------------------- identifiers */

// Identifiers with a known meaning on every module. The bundled dataset names many
// more data items but has no numbers for them, so those have to be typed in.
export const KNOWN_DIDS = [
  ["F190", "VIN"], ["F187", "Part number"], ["F188", "Software number"],
  ["F189", "Software version"], ["F18A", "Supplier"], ["F18C", "Serial number"],
  ["F191", "Hardware number"], ["F186", "Active session"], ["F100", "Variant"],
];

export function didLabel(did) {
  return KNOWN_DIDS.find(([id]) => id === did)?.[1] || did;
}

/* ----------------------------------------------------------- live values */

const PID_TEXT = {
  RPM: "Engine speed", SPEED: "Vehicle speed", COOLANT_TEMP: "Coolant temperature",
  ENGINE_LOAD: "Engine load", CONTROL_MODULE_VOLTAGE: "12 V system voltage",
  ELM_VOLTAGE: "Voltage at the adapter", THROTTLE_POS: "Throttle position",
  INTAKE_TEMP: "Intake air temperature", AMBIANT_AIR_TEMP: "Outside temperature",
  OIL_TEMP: "Oil temperature", MAF: "Air flow", FUEL_LEVEL: "Fuel level",
  FUEL_RATE: "Fuel use", RUN_TIME: "Time since engine start",
  INTAKE_PRESSURE: "Intake pressure", BAROMETRIC_PRESSURE: "Air pressure",
  TIMING_ADVANCE: "Ignition timing", SHORT_FUEL_TRIM_1: "Short fuel trim, bank 1",
  LONG_FUEL_TRIM_1: "Long fuel trim, bank 1", SHORT_FUEL_TRIM_2: "Short fuel trim, bank 2",
  LONG_FUEL_TRIM_2: "Long fuel trim, bank 2",
  HYBRID_BATTERY_REMAINING: "Hybrid battery charge",
  DISTANCE_W_MIL: "Distance with warning light on",
  DISTANCE_SINCE_DTC_CLEAR: "Distance since codes were cleared",
};

// Offered when the car has not said yet which values it has.
export const COMMON_PIDS = Object.keys(PID_TEXT);

export function pidLabel(name, description = null) {
  if (PID_TEXT[name]) return PID_TEXT[name];
  if (description) return description;
  const words = String(name || "").replace(/_/g, " ").toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

// The results of the last check on the Dashboard. The assistant sends them along: a
// saved session has no self-tests, so without them its verdict is never "ready".
export const lastPretrip = { checks: null };

// Scale ends and the warning/redline zones of an instrument, per known value.
const RANGES = {
  RPM: { min: 0, max: 7000, warn: 5500, redline: 6200, unit: "rpm" },
  SPEED: { min: 0, max: 240, warn: 130, unit: "km/h" },
  COOLANT_TEMP: { min: -40, max: 130, warn: 100, redline: 108, unit: "°C" },
  ENGINE_LOAD: { min: 0, max: 100, warn: 85, unit: "%" },
  THROTTLE_POS: { min: 0, max: 100, unit: "%" },
  INTAKE_TEMP: { min: -20, max: 90, warn: 70, unit: "°C" },
  MAF: { min: 0, max: 60, unit: "g/s" },
  FUEL_LEVEL: { min: 0, max: 100, unit: "%" },
  CONTROL_MODULE_VOLTAGE: { min: 8, max: 16, redline: 15.2, unit: "V" },
  ELM_VOLTAGE: { min: 8, max: 16, unit: "V" },
};

// What a known value is measured in when the server does not say.
export const metricUnit = (name) => RANGES[name]?.unit;

// `values` widens an unknown signal's scale so it is never pegged at a made-up end.
export function rangeFor(name, unit, values = []) {
  const known = RANGES[name];
  if (known) {
    const shown = measured(null, known.unit).unit;
    if (shown === known.unit) return { ...known, unit: unit || shown };
    // Round ends, a little outside the converted ones.
    const at = (value) => measured(value, known.unit).value;
    const range = { min: Math.floor(at(known.min) / 10) * 10,
      max: Math.ceil(at(known.max) / 10) * 10, unit: unit || shown };
    for (const zone of ["warn", "redline"]) {
      if (known[zone] !== undefined) range[zone] = Math.round(at(known[zone]));
    }
    return range;
  }
  const numbers = values.filter((v) => typeof v === "number" && Number.isFinite(v));
  const low = Math.min(0, ...numbers);
  const high = Math.max(100, ...numbers);
  const step = 10 ** Math.floor(Math.log10(Math.max(high - low, 1)));
  return { min: Math.floor(low / step) * step, max: high === 100 ? 100
    : Math.ceil(high / step) * step,
           unit: unit || "" };
}
