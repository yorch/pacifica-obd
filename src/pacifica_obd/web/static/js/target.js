// The "which module" controls: a named module, its request id and its bus.
//
// Picking a module sets both the id and the bus, because an id sent on the wrong bus
// reaches nothing, or a different module. A typed id that is not valid is an error,
// never a silent fallback to another target.

import { h, mount, on } from "./dom.js";
import { field, select } from "./components.js";
import { busOptions, defaultBus, loadEcus, loadModuleMap, moduleNamer } from "./vehicle.js";

export function parseId(text) {
  const value = String(text || "").trim().toUpperCase().replace(/^0X/, "");
  return /^[0-7][0-9A-F]{2}$/.test(value) ? value : null;
}

const keyOf = (ecu) => `${ecu.bus}:${ecu.request}`;

export function targetPicker(ctx, { module = "", bus = null, onChange = null } = {}) {
  const ecuField = select({ label: "Module", value: "",
    options: [{ value: "", label: "Loading…" }] });
  const idField = field({ label: "Request ID", value: module, placeholder: "e.g. 7E0",
    mono: true });
  const busField = select({ label: "Network", value: bus || defaultBus(ctx),
    options: busOptions() });
  const ecuNode = ecuField.querySelector("select");
  const idNode = idField.querySelector("input");
  const busNode = busField.querySelector("select");
  let ecus = [];

  const changed = () => { if (onChange) onChange(current()); };
  const match = () => ecus.find((ecu) => ecu.request === parseId(idNode.value)
    && ecu.bus === busNode.value) || null;

  function current() {
    return { module: parseId(idNode.value), bus: busNode.value, ecu: match() };
  }

  function follow() { const ecu = match(); ecuNode.value = ecu ? keyOf(ecu) : ""; }

  on(ecuNode, "change", () => {
    const ecu = ecus.find((item) => keyOf(item) === ecuNode.value);
    if (ecu) {
      idNode.value = ecu.request;
      busNode.value = ecu.bus;
      idNode.removeAttribute("aria-invalid");
    }
    changed();
  });
  on(busNode, "change", () => { follow(); changed(); });
  on(idNode, "change", () => {
    const bad = idNode.value.trim() && !parseId(idNode.value);
    idNode.setAttribute("aria-invalid", bad ? "true" : "false");
    follow();
    changed();
  });

  // The dataset's list lacks modules it has no data items for, such as the engine
  // computer; the module map has those.
  const ready = Promise.all([loadEcus(), loadModuleMap(),
    moduleNamer()]).then(([rows, map, nameOf]) => {
    const all = [...rows, ...Object.entries(map.bundled || {})
      .flatMap(([bus_, list]) => list.map((row) => ({ ...row, bus: bus_ })))];
    const byKey = new Map();
    for (const ecu of all) {
      if (ecu.request && ecu.bus && !byKey.has(keyOf(ecu))) byKey.set(keyOf(ecu), ecu);
    }
    ecus = [...byKey.values()].map((ecu) => ({ ...ecu, title: nameOf(ecu.bus, ecu.request) }))
      .sort((a, b) => a.title.localeCompare(b.title));
    mount(ecuNode, h("option", { value: "", text: "Other (type the ID)" }),
      ecus.map((ecu) => h("option", { value: keyOf(ecu), text: `${ecu.title} (${ecu.request})` })));
    follow();
  }).catch(() => { mount(ecuNode, h("option", { value: "", text: "List not available" })); });

  return {
    fields: [ecuField, idField, busField],
    ready,
    current,
    // The target to send to, or an Error that says what is missing.
    require() {
      const target = current();
      if (!target.module) {
        idNode.setAttribute("aria-invalid", "true");
        idNode.focus();
        throw new Error(idNode.value.trim()
          ? `${idNode.value.trim()} is not a module ID. It has three characters, such as 7E0.`
          : "Choose a module, or type its ID.");
      }
      return target;
    },
  };
}
