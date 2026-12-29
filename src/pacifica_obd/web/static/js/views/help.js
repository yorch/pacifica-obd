// Help (#/help): where to do what, what the words mean, and what a result means.
// Works offline and needs no car.

import { h, mount } from "../dom.js";
import { card, dataTable } from "../components.js";

const TASKS = [
  ["Is my car all right before a trip?", "#/", "Dashboard", "Press Check the car."],
  ["The engine light is on", "#/", "Dashboard",
    "Shows the engine codes (stored, pending and permanent) and "
    + "the values from the moment the fault was set."],
  ["Which modules have a fault?", "#/modules", "Modules", "Scan, then read the codes."],
  ["Watch or record a value while driving", "#/live", "Live",
    "Choose values, press Start. Let a passenger do it."],
  ["Is the hybrid battery healthy?", "#/battery", "Hybrid battery", "Plug-in hybrids only."],
  ["Something to give to a mechanic", "#/reports", "Reports", "Make a report, then choose One page for a mechanic and print it."],
  ["Did the repair work?", "#/repairs", "Repairs",
    "Start one before you change anything. It scans the car before and after, and compares."],
  ["Find an old scan or recording", "#/db", "Database", "Everything that was saved."],
  ["Have a result explained", "#/assistant", "Assistant",
    "Needs your own AI key, set up in Settings."],
];

const WORDS = [
  ["Trouble code (DTC)", "A fault a module noticed and wrote down, such as P0301."],
  ["Active", "The fault is there now."],
  ["Pending", "Seen once and not confirmed yet. It may go away by itself."],
  ["Stored", "Confirmed earlier. It may or may not still be there."],
  ["Permanent",
    "An emissions fault that only the car itself can remove, once its own test passes."],
  ["Past code (history)", "The fault happened before and is not there now. It is shown as a past "
    + "code and is not in the count of codes, but the check still says Needs attention, so that "
    + "you can watch whether it comes back."],
  ["Not tested", "The module has not run its test yet. This says nothing about a fault."],
  ["Freeze frame", "The engine's values at the moment a code was set."],
  ["Readiness",
    "The car's own emissions self-tests. After a repair they need some driving to finish."],
  ["Module", "One of the small computers in the car: engine, brakes, airbags and so on."],
  ["Networks (CAN-C, CAN-IHS)", "The two cable networks the modules sit on: main and comfort."],
  ["VIN", "The car's 17-character serial number."],
  ["DID", "The number of one value a module can report. Read with UDS service 0x22."],
  ["Security Gateway (SGW)",
    "A lock in 2018 and newer cars. Reading works; it blocks most writes."],
  ["NRC", "The reason code a module gives when it refuses a request."],
];

const RESULTS = [
  ["Not read", "Nobody asked yet. It says nothing about the car."],
  ["No answer",
    "The module stayed silent: ignition off, the other network, or it does not know the question. "
    + "It does not mean the module is fine."],
  ["Refused", "The module answered, but declined."],
  ["Not supported", "The car does not offer this value."],
  ["Wrong module answered", "The answer came from somewhere else, so it was thrown away."],
  ["Partial", "Stopped before the end. What was read up to then is kept."],
];

const VERDICTS = [
  ["Do not drive", "A fault in the airbags, brakes or steering, or a misfire, is there now.",
    "Leave the car parked and have it looked at or towed."],
  ["Needs attention", "Another code was found, now or in the past, or the engine light is on.",
    "Read what the check says to do: some can wait, some should be looked at soon."],
  ["Not fully checked", "Nothing bad was found, but something did not answer.",
    "Turn the ignition on and check again. The result names what is missing."],
  ["Ready to drive", "Every module was read and none has a code. A radio, seat, door or "
    + "climate module that cannot report codes is named as not checked.",
    "Look at the tyres, lights and fluids yourself: the check cannot see them."],
];

const COMMANDS = [
  ["ports, info", "#/settings", "Settings"], ["vin, readiness, dtc, freeze, scan", "#/",
    "Dashboard"],
  ["live, watch, monitor", "#/live", "Live"], ["modules, dtc-all, module-map", "#/modules",
    "Modules"],
  ["read-did, module-info", "#/dids", "DIDs / module info"], ["capture", "#/capture", "Capture"],
  ["history, show, vehicles", "#/db", "Database"], ["dump", "#/reports", "Reports"],
  ["security", "#/security", "Security access"], ["write-did, routine", "#/writes",
    "Guarded writes"],
];

export function render(root) {
  const list = (title, labels, rows) => card({ title, flush: true, body: dataTable({ rows,
    columns: labels.map((label, index) => ({ label, render: (row) => row[index] })) }) });
  const link = (target, text) => h("a", { href: target, text });
  mount(root,
    h("div.view__head", null, h("div", null, h("h1", { text: "Help" }),
      h("div.sub", { text: "What to open for what, and what the words mean. Nothing here needs "
        + "the car." }))),
    list("I want to…", ["Question", "Open", "Then"],
      TASKS.map(([what, target, name, then]) => [what, link(target, name), then])),
    card({ title: "Before you start", body: h("ul", null,
      h("li", { text: "Plug the adapter into the car and this computer, and turn the ignition on." }),
      h("li", { text: "Close other programs that use the adapter. Only one can talk to the car at "
        + "a time." }),
      h("li", { text: "Reading changes nothing in the car. Nothing is cleared or written unless "
        + "the server was started for writing and you confirm each step." })) }),
    list("What the check says", ["Result", "Why", "What to do"], VERDICTS),
    list("What the words mean", ["Word", "Meaning"], WORDS),
    list("What a result means", ["Result", "Meaning"], RESULTS),
    card({ title: "Stopping and recording", body: h("ul", null,
      h("li", { text: "Stop at the top of the page ends whatever is talking to the car. What was "
        + "read is kept." }),
      h("li", { text: "A recording that is saved to the database goes on when you leave Live or "
        + "close the page, "
        + "until you press Stop or it reaches its time limit." }),
      h("li", { text: "Values you only watch stop shortly after you leave Live." })) }),
    list("Command line and screens", ["Command", "Screen"],
      COMMANDS.map(([command, target, name]) => [h("code.mono", { text: command }),
        link(target, name)])));
  return {};
}
