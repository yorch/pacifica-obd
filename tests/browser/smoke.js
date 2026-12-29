// Browser smoke test of the web UI, against the demo server. No car, no network.
//
//   node tests/browser/smoke.js            (needs `playwright` where node can find it)
//
// Starts its own server on port 8811 (PORT overrides) with a throw-away data folder,
// visits every screen, and exercises the things static checks cannot see. Exits 1 on
// the first run with any failed check. SHOTS=dir also saves a picture of each screen.

const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { chromium } = require("playwright");

const ROOT = path.resolve(__dirname, "../..");
const PORT = process.env.PORT || "8811";
const BASE = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
const SHOTS = process.env.SHOTS;
const SCREENS = ["/", "/live", "/modules", "/battery", "/dids", "/capture", "/repairs", "/raw", "/security",
                 "/writes", "/db", "/reports", "/assistant", "/settings", "/help"];

const failures = [];
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures.push(what);
}

async function startServer(home) {
  // The user's own database, key or provider settings must not reach a test server.
  const clean = Object.fromEntries(Object.entries(process.env)
    .filter(([name]) => !name.startsWith("PACIFICA_OBD_")));
  const server = spawn(PYTHON, ["-m", "pacifica_obd.web", "--demo", "--port", PORT, ...(process.argv.slice(2))],
    { cwd: ROOT, env: { ...clean, PACIFICA_OBD_HOME: home }, stdio: ["ignore", "pipe", "pipe"] });
  let log = "";
  server.stdout.on("data", (chunk) => { log += chunk; });
  server.stderr.on("data", (chunk) => { log += chunk; });
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (server.exitCode !== null) throw new Error(`the server stopped:\n${log}`);
    try { if ((await fetch(`${BASE}/api/health`)).ok) return server; } catch { /* not up yet */ }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  server.kill();
  throw new Error(`the server did not start:\n${log}`);
}

async function newPage(browser, options) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, ...options });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.problems = [];
  page.posts = [];
  page.on("console", (message) => {
    if (message.type() === "error") page.problems.push(message.text());
  });
  page.on("pageerror", (error) => page.problems.push(error.message));
  page.on("request", (request) => {
    if (request.method() === "POST") page.posts.push(new URL(request.url()).pathname);
  });
  page.open = async (screen) => {
    await page.goto(`${BASE}/#${screen}`);
    await page.locator("#view h1").first().waitFor();
    await page.waitForTimeout(350);     // let the first loads land
  };
  return page;
}

async function everyScreen(browser, { width, dark }) {
  const page = await newPage(browser, { viewport: { width, height: 900 },
    colorScheme: dark ? "dark" : "light" });
  const mode = `${width}px ${dark ? "dark" : "light"}`;
  const wide = [];
  const unnamed = [];
  for (const screen of SCREENS) {
    await page.open(screen);
    const found = await page.evaluate(() => {
      const visible = (node) => node.offsetParent !== null;
      const named = (node) => node.labels?.length || node.getAttribute("aria-label")
        || node.getAttribute("aria-labelledby") || node.textContent.trim() || node.title;
      return { overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
        unnamed: [...document.querySelectorAll("button, input, select, textarea, a[href]")]
          .filter((node) => visible(node) && !named(node)).map((node) => node.outerHTML.slice(0, 80)) };
    });
    if (found.overflow) wide.push(screen);
    unnamed.push(...found.unnamed.map((html) => `${screen} ${html}`));
    if (SHOTS) {
      await page.screenshot({ fullPage: true,
        path: path.join(SHOTS, `${width}${dark ? "D" : "L"}${screen.replace("/", "_")}.png`) });
    }
  }
  check(!page.problems.length, `${mode}: every screen opens without console errors ${page.problems.join("; ")}`);
  check(!wide.length, `${mode}: no screen scrolls sideways ${wide.join(" ")}`);
  check(!unnamed.length, `${mode}: every control has a name ${unnamed.join("; ")}`);
  await page.context().close();
}

async function linksOnlyPrefill(browser) {
  const page = await newPage(browser);
  for (const screen of ["/modules?auto=1", "/battery?auto=1&record=1", "/battery?sweep=1",
    "/live?start=1&collect=1", "/security?module=744&auto=preview", "/assistant?ask=hello&auto=explain",
    "/settings?ai=test", "/?auto=1"]) await page.open(screen);
  const acting = page.posts.filter((url) => !/\/(stop|preview)$/.test(url) || url.includes("security"));
  check(!acting.length, `a link never starts a read, a stream or a prompt ${acting.join(" ")}`);
  await page.context().close();
}

async function raw(page) {
  await page.open("/raw");
  await page.locator("#raw-command").fill("22F190");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const reply = page.locator(".code-block").first();
  await reply.waitFor();
  check(/62 ?F1 ?90/i.test(await reply.innerText()), "the raw console sends and shows the reply");
}

async function dashboard(page) {
  await page.open("/");
  check(/demo/i.test(await page.locator("#banner-host, .banner--demo").first().innerText()),
    "demo data is labelled as demo");
  await page.locator("#check-run").click();
  await page.locator("#check-cancel").waitFor({ state: "hidden", timeout: 30000 });
  const verdict = await page.locator(".verdict").first().innerText();
  check(verdict.trim().length > 0, `the pre-trip check gives a verdict: ${verdict.split("\n")[0]}`);
}

// Standing at the car with a phone: the answer, the button and the chart all have to fit.
async function phoneBattery(browser) {
  const page = await newPage(browser, { viewport: { width: 360, height: 740 }, isMobile: true,
    hasTouch: true });
  let fail = false;
  await page.route("**/api/battery/read", async (route) => {
    if (fail) return route.fulfill({ status: 503, contentType: "application/json",
      body: JSON.stringify({ error: { kind: "adapter", message: "The adapter is gone." } }) });
    const body = await (await route.fetch()).json();
    const values = Array.from({ length: 96 }, (_, i) => (i === 70 ? 3740 : 3800));
    Object.assign(body.pack_voltage, { source: "cells_sum" });
    Object.assign(body.cells, { values_mv: values, index: values.map((_, i) => i + 1),
      min_mv: 3740, max_mv: 3800, mean_mv: 3799.4, min_index: 71, max_index: 1 });
    return route.fulfill({ json: body });
  });
  await page.open("/battery");
  const button = page.getByRole("button", { name: "Read the battery" });
  const box = await button.boundingBox();
  check(box.height >= 44 && box.y + box.height <= 740 && box.y > 600,
    "phone: the read button is big and under the thumb");
  check(!(await page.locator("#batt-cells-did").isVisible()), "phone: the set-up is folded away");
  await button.tap();
  await page.locator(".batt-chart").first().waitFor();
  await page.waitForTimeout(200);
  const answer = await page.locator(".verdict__word").boundingBox();
  const top = await page.locator(".topbar").boundingBox();
  check(answer.y >= top.y + top.height && answer.y < 400, "phone: the answer is in view after a read");
  check(await page.locator(".batt-chart").count() === 3, "phone: 96 cells are split into three rows");
  check(/^Cell 71: 3740 mV/.test(await page.locator(".batt-readout").innerText()),
    "phone: the weakest cell is named first");
  check(await page.getByText("sum of the cells").isVisible(),
    "phone: a pack voltage that was worked out says so");
  const row = page.locator(".batt-chart").nth(1);
  await row.scrollIntoViewIfNeeded();
  await row.tap({ position: { x: 44, y: 60 } });
  check(/^Cell 33: 3800 mV/.test(await page.locator(".batt-readout").innerText()),
    "phone: a tap says what a cell is");

  fail = true;
  await button.tap();
  await page.getByText("The values below are the earlier ones").waitFor();
  const belowBar = (selector) => page.evaluate((name) =>
    document.querySelector(name).getBoundingClientRect().top
      >= document.querySelector(".topbar").getBoundingClientRect().bottom, selector);
  check(await belowBar(".battery__error h2"), "phone: the error is not under the top bar");
  check(await page.locator(".battery--old .verdict__word").count() === 1,
    "phone: a failed read keeps the earlier values, marked as old");
  fail = false;
  await button.tap();
  await page.locator(".battery--old").first().waitFor({ state: "detached" });
  check(await page.getByText("The values below are the earlier ones").count() === 0,
    "phone: a good read clears the error");

  await page.setViewportSize({ width: 844, height: 390 });
  await page.waitForFunction(() => document.querySelectorAll(".batt-chart").length === 1);
  check(true, "phone: turning it draws the chart again");
  await page.setViewportSize({ width: 320, height: 640 });
  await page.waitForFunction(() => document.querySelectorAll(".batt-chart").length === 3);
  check(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
    "phone: a 320 px screen does not scroll sideways");
  await button.tap();
  await page.locator(".battery--old").first().waitFor({ state: "detached" });
  await page.waitForTimeout(200);
  check(await belowBar(".verdict .eyebrow"), "phone: at 320 px the time of the read is in view");
  const errors = page.problems.filter((text) => !/503/.test(text));
  check(!errors.length, `phone: no console errors ${errors.join("; ")}`);
  await page.context().close();
}

async function modules(browser) {
  const page = await newPage(browser);    // the Dashboard's check would fill this list
  await page.open("/modules");
  await page.getByRole("button", { name: "Find modules" }).click();
  await page.locator("#module-tree details").first().waitFor({ timeout: 30000 });
  await page.locator("#scan-cancel:disabled").waitFor({ timeout: 30000 });
  const tree = await page.locator("#module-tree").innerText();
  check(/not read/i.test(tree) && !/no codes/i.test(tree), "modules say their codes are not read yet");
  await page.context().close();
}

// The demo car answers at once. This keeps a code scan running until it is cancelled or
// let go, and lists it as a job, as the server does with a real car.
async function holdScan(page) {
  const held = { cancelled: false, bodies: [], started: null };
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  held.letGo = () => release();
  let waiting = false;
  held.started = new Promise((resolve) => { held.arrived = resolve; });
  await page.route("**/api/uds/dtc-all", async (route) => {
    held.bodies.push(route.request().postDataJSON());
    waiting = true;
    held.arrived();
    await gate;
    waiting = false;
    if (!held.cancelled) { await route.continue(); return; }
    await route.fulfill({ json: { buses: ["can-c"], cancelled: true, incomplete: true,
      total_dtcs: 0, modules: [{ bus: "can-c", request_id: "744", response_id: "4C4",
        status: "ok", dtcs: [] }] } });
  });
  await page.route("**/api/jobs", (route) => (waiting ? route.fulfill({ json: { jobs: [
    { id: "held", name: "uds-dtc-all", state: "running", holds_bus: false, progress: {
      kind: "probe", service: "22F100", request_id: "740", bus: "can-c" } }] } })
    : route.continue()));
  await page.route("**/api/jobs/held/cancel", async (route) => {
    held.cancelled = true;
    release();
    await route.fulfill({ json: { cancelled: true } });
  });
  held.end = async () => { release(); await page.unrouteAll({ behavior: "wait" }); };
  return held;
}

const go = async (page, to) => {
  await page.locator(`.rail a[href="#${to}"]`).click();
  await page.waitForFunction((path) => location.hash === `#${path}`, to);
  await page.waitForTimeout(150);
};
const told = (page, text) => page.locator("#announcer", { hasText: text }).waitFor({
  state: "attached" });

async function leaveDuringCheck(browser) {
  const page = await newPage(browser);
  await page.open("/");
  check(await page.locator("#announcer[role=status]").count() === 1,
    "the region that announces results is there from the start");
  let held = await holdScan(page);
  await page.locator("#check-run").click();
  await held.started;
  await go(page, "/modules");
  await page.getByRole("button", { name: "Scan everything" }).isDisabled()
    .then((off) => check(off, "a scan cannot be started while the check runs"));
  await go(page, "/capture");
  await page.getByRole("button", { name: "Start capture" }).click();
  await page.locator(".toast", { hasText: "still running" }).waitFor();
  check(!page.posts.includes("/api/uds/capture"), "a capture does not queue behind the check");
  await go(page, "/");
  await page.locator("#check-cancel").waitFor();
  await page.getByText("Main (CAN-C), 740").waitFor();
  const bar = page.locator(".progress").first();
  check(Number(await bar.getAttribute("aria-valuenow")) > 10,
    "coming back shows the running check with its progress");
  await go(page, "/help");
  held.letGo();
  await told(page, "Do not drive");
  await go(page, "/");
  await page.locator(".verdict", { hasText: "Do not drive" }).waitFor();
  check(true, "a check that finished on another screen is announced, and there on return");
  check(/What to do next[\s\S]*towed/.test(await page.locator(".verdict").innerText()),
    "the verdict says what to do next");

  held = await holdScan(page);       // replaces the first, which stays: see leaveDuringCapture
  // This time the engine has nothing to say, so only the earlier check knows the fault.
  await page.route("**/api/obd/dtc", (route) => route.fulfill({ json: { stored: [], pending: [],
    permanent: [], total: 0, read: { stored: "ok", pending: "ok", permanent: "ok" } } }));
  await page.route("**/api/obd/readiness", (route) => route.fulfill({ json: { available: true,
    mil: false, dtc_count: 0, monitors: [] } }));
  await page.locator("#check-run").click();
  await held.started;
  await go(page, "/help");
  await go(page, "/");
  await page.locator("#check-cancel").click();
  await page.locator("#check-run").waitFor();
  const text = await page.locator("#view").innerText();
  check(held.cancelled && /stopped before it finished/.test(text),
    "Cancel works after coming back, and the check stays marked as stopped");
  check(/The check at .* said "Do not drive"/.test(text),
    "a stopped check does not take back an earlier Do not drive");
  await held.end();
  check(!page.problems.length, `leaving during a check raises no error ${page.problems.join("; ")}`);
  await page.context().close();
}

// A capture or a report goes on while another screen is open, and what it made is there on
// return. `hold` keeps the request open until it is let go.
async function leaveDuringCapture(browser) {
  const page = await newPage(browser);
  // One route for the whole test. Taking routes away while a status poll is on its way can
  // leave a route that is added next without effect.
  let statusVin = null;
  await page.route("**/api/status", async (route) => {
    const json = await (await route.fetch()).json();
    if (statusVin) json.adapter.vin = statusVin;
    await route.fulfill({ json });
  });
  const hold = async (url, name) => {
    let letGo;
    const gate = new Promise((resolve) => { letGo = resolve; });
    let waiting = true;
    await page.route(`**${url}`, async (route) => {
      await gate;
      waiting = false;
      await route.continue();
    });
    await page.route("**/api/jobs", (route) => (waiting ? route.fulfill({ json: { jobs: [
      { id: "held", name, state: "running", holds_bus: false, progress: {
        kind: "module", request_id: "740", bus: "can-c" } }] } }) : route.continue()));
    return letGo;
  };
  await page.open("/capture");
  let letGo = await hold("/api/uds/capture", "uds-capture");
  await page.getByLabel("Network").selectOption("can-c");
  await page.getByRole("button", { name: "Start capture" }).click();
  await page.getByText("Read module 740").waitFor();
  await go(page, "/reports");
  await page.getByRole("button", { name: "Make the report" }).click();
  await page.locator(".toast", { hasText: "The capture is still running" }).waitFor();
  await go(page, "/capture");
  check(await page.getByText("Read module 740").count() === 1
    && await page.getByRole("button", { name: "Start capture" }).isDisabled()
    && await page.getByRole("button", { name: "Cancel" }).isEnabled()
    && await page.getByLabel("Network").inputValue() === "can-c",
  "coming back shows the running capture, its log, its settings and Cancel");
  await go(page, "/help");
  letGo();
  await told(page, "The capture has finished");
  await go(page, "/capture");
  await page.getByRole("link", { name: "Make a report" }).waitFor();
  check(/Capture complete/.test(await page.locator("#view").innerText()),
    "a capture that finished on another screen is there on return");

  await go(page, "/reports");
  letGo = await hold("/api/reports/dump", "reports-dump");
  await page.getByRole("button", { name: "Make the report" }).click();
  await page.getByText("You can use the other screens").waitFor();
  await go(page, "/help");
  letGo();
  await told(page, "The report is ready");
  await go(page, "/reports");
  await page.locator("iframe.report-frame").waitFor();
  check(true, "a report that finished on another screen is open on return");
  await page.getByRole("button", { name: "One page for a mechanic" }).click();
  await page.locator("#compare-run:enabled").click();
  await page.locator("#compare-result").getByText("the same").waitFor();
  const pair = await page.getByLabel("Later scan").inputValue();
  await go(page, "/help");
  await go(page, "/reports");
  await page.locator('iframe[title="One-page summary"]').waitFor();
  await page.locator("#compare-result").getByText("the same").waitFor();
  check(await page.getByLabel("Later scan").inputValue() === pair,
    "the open page and the comparison are there after another screen");

  // The plug moves to another car, but the status still has the VIN read at connecting.
  const first = "2C4RC1BG0MR000001";
  statusVin = first;
  await page.waitForResponse("**/api/status");
  const second = "2C4RC1BG0MR000009";
  await page.route("**/api/uds/capture", async (route) => {
    const { vin, ...rest } = route.request().postDataJSON();
    const json = await (await route.fetch({ postData: rest })).json();
    await route.fulfill({ json: { ...json, vin: second, ...(vin ? { aborted: "vin_mismatch",
      vin_mismatch: { entered: vin, reported: second } } : {}) } });
  });
  await go(page, "/capture");
  await page.getByRole("button", { name: "Start capture" }).click();
  await page.locator("#view").getByText(second).waitFor();
  await page.waitForTimeout(5000);
  check(await page.locator("#view").getByText(second).count() === 1,
    "a capture of a second car stays, although the status still names the first");
  await go(page, "/reports");
  await page.getByText("No report open").waitFor();
  check(true, "the report of the first car does not open by itself any more");
  await go(page, "/capture");
  await page.getByLabel("VIN (optional)").fill(first);
  await page.getByRole("button", { name: "Start capture" }).click();
  await page.getByRole("button", { name: "Use the VIN I typed" }).waitFor();
  await go(page, "/help");
  await go(page, "/capture");
  check(await page.getByLabel("VIN (optional)").inputValue() === ""
    && await page.getByRole("button", { name: "Use the VIN I typed" }).isVisible(),
  "the question which VIN is right is still there on return, and the typed VIN is not reused");
  const again = page.waitForRequest("**/api/uds/capture");
  await page.getByRole("button", { name: "Use the VIN I typed" }).click();
  check((await again).postDataJSON().vin === first, "its answer still sends the typed VIN");
  await page.locator(".progress").waitFor({ state: "hidden" });

  // Another car: what was captured from the first one must not look like this one's.
  statusVin = "2C4RC1BG0MR000002";
  await go(page, "/capture");
  await page.getByText("Nothing captured yet").waitFor({ timeout: 10000 });
  check(true, "a capture of another car is dropped from the screen");
  check(!page.problems.length, `leaving a capture raises no error ${page.problems.join("; ")}`);
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await page.context().close();
}

async function leaveDuringScan(browser) {
  const page = await newPage(browser);
  await page.open("/modules");
  let held = await holdScan(page);
  await page.getByRole("button", { name: "Scan everything" }).click();
  await held.started;
  check(held.bodies[0].bus === "both", "Scan everything covers both networks");
  await go(page, "/");
  await page.locator("#check-run").click();
  await page.locator(".toast", { hasText: "still running" }).waitFor();
  await go(page, "/modules");
  await page.locator("#scan-cancel:enabled").waitFor();
  await page.getByText("Step 1 of 2: Reading trouble codes").first().waitFor();
  check(true, "coming back to Modules shows the running scan");
  await go(page, "/help");
  await page.locator("#stop-btn").evaluate((button) => { button.disabled = false; });
  await page.locator("#stop-btn").click();
  await told(page, "incomplete");
  await go(page, "/modules");
  check(held.cancelled && /INCOMPLETE/.test(await page.locator("#mod-summary").innerText()),
    "Stop at the top ends a scan from any screen, and it stays marked incomplete");
  await held.end();
  await page.open("/modules?bus=can-ihs");
  check(await page.getByLabel("Network").first().inputValue() === "can-ihs",
    "a link to one network is respected");
  check(!page.problems.length, `leaving during a scan raises no error ${page.problems.join("; ")}`);
  await page.context().close();
}

async function oneLatestScan(browser) {
  const page = await newPage(browser);
  await page.open("/");
  await page.locator("#check-run").click();
  await page.locator(".verdict").waitFor({ timeout: 30000 });
  const tile = page.locator(".kpi", { hasText: "Codes in all modules" });
  check(/1 past code[\s\S]*7 of 8 modules read[\s\S]*read \d/.test(await tile.innerText()),
    "the tile has the past code, what was read and when");
  await page.getByText("see all modules").click();
  await page.locator("#module-tree details").first().waitFor();
  const cluster = page.locator("#module-tree details", { hasText: "742" });
  check(/1 past code/.test(await cluster.locator("summary").first().innerText()),
    "the check fills Modules, and a past code is not \"No codes\"");
  await page.getByLabel("Only modules with codes").check();
  check(await cluster.count() === 1 && await page.locator("#module-tree > div > details").count() === 2,
    "the filter for modules with codes keeps the one with a past code");
  await page.waitForTimeout(50);
  await page.getByRole("button", { name: "Read trouble codes" }).click();
  await told(page, "Scan finished. 1 trouble code and 1 past code in 7 modules");
  check(true, "the end of a scan is announced with what it found");
  await go(page, "/");
  await page.getByText(/A newer scan at .* found 1 code, 1 past code \(1 active now\)/).waitFor();
  check(/no longer current[\s\S]*Do not drive/i.test(await page.locator(".verdict").innerText()),
    "a verdict older than the newest scan is not shown as current, and Do not drive stays");
  // Another car: its VIN comes with the next status.
  await page.route("**/api/status", async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.adapter.vin = "2C4RC1BG0MR000002";
    await route.fulfill({ json });
  });
  await page.locator(".verdict").waitFor({ state: "detached", timeout: 10000 });
  await go(page, "/modules");
  check(/Nothing scanned yet/.test(await page.locator("#mod-summary").innerText()),
    "results of one car are gone once another car answers");
  await page.unrouteAll({ behavior: "wait" });
  await page.context().close();
}

async function scanProgress(browser) {
  const page = await newPage(browser);
  await page.open("/help");
  const steps = await page.evaluate(async () => {
    const { scanFraction } = await import("/js/jobs.js");
    const out = [];
    for (const bus of ["can-c", "can-ihs"]) {
      for (const service of ["1003", "22F100", "22F190"]) {
        for (const id of ["620", "700", "780", "7FF"]) {
          out.push({ kind: "probe", service, request_id: id, bus });
        }
      }
      for (const id of ["742", "7E0"]) {
        out.push({ kind: "module", service: "22F190", request_id: id, bus });
      }
    }
    return out.map((event) => scanFraction(event,
      { buses: ["can-c", "can-ihs"], readsAfter: true }));
  });
  check(steps.every((value, index) => !index || value >= steps[index - 1])
    && steps.at(-1) <= 1 && steps.at(-1) > 0.98, "the progress of a scan never goes backwards");
  await page.context().close();
}

// Unplugged and plugged in again, by someone whose car does not give its VIN.
async function reconnected(browser) {
  const page = await newPage(browser);
  let attached = true;
  // Both answers say whether the adapter is there; the top bar reads the health one.
  for (const url of ["**/api/status", "**/api/health"]) {
    await page.route(url, async (route) => {
      const response = await route.fetch();
      const json = await response.json();
      if ("attached" in json) json.attached = attached;
      Object.assign(json.adapter, { attached, vin: null });
      await route.fulfill({ json });
    });
  }
  for (const url of ["**/api/obd/dtc", "**/api/uds/dtc-all"]) {
    await page.route(url, async (route) => {
      const response = await route.fetch();
      await route.fulfill({ json: { ...await response.json(), vin: null } });
    });
  }
  await page.open("/");
  await page.locator("#check-run").click();
  await page.locator(".verdict").waitFor({ timeout: 30000 });
  const polled = () => page.waitForResponse(/api\/status/);
  await polled();
  check(await page.getByText("was reconnected").count() === 0, "no doubt while it stays connected");
  attached = false;
  // Not by counting answers: those on their way can still be from before the unplugging.
  await page.locator('[data-action="connect"]').waitFor({ timeout: 12000 });
  attached = true;
  await page.getByText("not certain that all of this is from the same car").waitFor({ timeout: 12000 });
  check(/no longer current/i.test(await page.locator(".verdict").innerText()),
    "after a reconnect without a VIN the old result is marked as possibly another car's");
  await page.unrouteAll({ behavior: "wait" });
  await page.context().close();
}

// The plug moved to another car, whose scan was stopped before it said which car it is.
async function stoppedWithoutVin(browser) {
  const page = await newPage(browser);
  await page.open("/");
  await page.locator("#check-run").click();
  await page.locator(".verdict").waitFor({ timeout: 30000 });
  await page.route("**/api/uds/dtc-all", (route) => route.fulfill({ json: { vin: null,
    cancelled: true, incomplete: true, total_dtcs: 1, buses: ["can-c"], modules: [{ bus: "can-c",
      request_id: "7E0", response_id: "7E8", status: "ok", raw: "",
      dtcs: [{ code: "P0420", state: "active", status: 9 }] }] } }));
  await page.open("/modules");
  await page.getByRole("button", { name: "Read trouble codes" }).click();
  const doubt = page.getByText("not certain that all of this is from the same car");
  await page.locator("#scan-cancel:disabled").waitFor();
  // The status still names the car that was connected first; that proves nothing.
  for (let poll = 0; poll < 2; poll += 1) await page.waitForResponse(/api\/status/);
  await page.waitForTimeout(200);
  check(await doubt.isVisible(),
    "a stopped scan without a VIN is not silently merged with the last car's codes");
  // A verdict that cannot be worked out must not leave the old one looking current.
  await page.route("**/api/pretrip/verdict", (route) => route.fulfill({ status: 500,
    json: { error: { code: "internal", kind: "internal", message: "no verdict" } } }));
  await page.open("/");
  await page.locator("#check-run").click();
  await page.locator("#check-run:enabled").waitFor({ timeout: 30000 });
  const old = page.locator(".verdict");
  check(!(await old.count()) || /no longer current/i.test(await old.innerText()),
    "a failed verdict does not leave the old one looking current");
  await page.context().close();
}

// A radio without a trouble-code service does not keep the car from READY, but is named.
async function radioWithoutCodes(browser) {
  const page = await newPage(browser);
  const module = (bus, id, more) => ({ bus, request_id: id, response_id: null, status: "ok",
    raw: "5902FF", dtcs: [], ...more });
  await page.route("**/api/obd/dtc", (route) => route.fulfill({ json: { vin: null, stored: [],
    pending: [], permanent: [], total: 0,
    read: { stored: "ok", pending: "ok", permanent: "ok" } } }));
  await page.route("**/api/obd/readiness", (route) => route.fulfill({ json: { available: true,
    mil: false, dtc_count: 0, monitors: [] } }));
  await page.route("**/api/uds/dtc-all", (route) => route.fulfill({ json: { vin: null,
    cancelled: false, incomplete: true, total_dtcs: 0, buses: ["can-c", "can-ihs"],
    range: ["700", "7FF"], modules: [
      ...["744", "747", "75A", "7E0"].map((id) => module("can-c", id)),
      module("can-ihs", "7BF", { status: "not_supported", raw: "7F1911" })] } }));
  await page.open("/");
  await page.locator("#check-run").click();
  const result = page.locator(".verdict");
  await result.waitFor({ timeout: 30000 });
  const text = await result.innerText();
  check(await page.locator(".verdict--ok").count() === 1 && /Not checked, because.*7BF/.test(text)
    && !(await page.getByText("Could not be checked").count()),
  "a radio that cannot report codes is named, and does not prevent READY");
  // But not if it had a code before: this check cannot tell whether that is gone.
  const again = async (radio) => {
    await page.route("**/api/uds/dtc-all", (route) => route.fulfill({ json: { vin: null,
      cancelled: false, incomplete: false, total_dtcs: 0, buses: ["can-c", "can-ihs"],
      range: ["700", "7FF"], modules: [
        ...["744", "747", "75A", "7E0"].map((id) => module("can-c", id)),
        module("can-ihs", "7BF", radio)] } }));
    const done = page.waitForResponse("**/api/pretrip/verdict");
    await page.locator("#check-run").click();
    await done;
    await page.locator("#check-run:visible").waitFor();
    return (await page.locator(".verdict__word").innerText()).trim();
  };
  const none = { status: "not_supported", raw: "7F1911" };
  const words = [await again({ dtcs: [{ code: "B1473", state: "active", status: "8B" }] }),
    await again(none), await again(none)];
  check(words.every((word) => word === "Needs attention")
    && await page.getByText("still stands").count() === 1,
  `a code of a radio that cannot report any more still stands (${words.join(", ")})`);
  check(await again({}) === "Ready to drive", "until the radio is read without a code");
  await page.context().close();
}

async function unplugged(browser) {
  const page = await newPage(browser);
  await page.route("**/api/uds/dtc-all", (route) => route.fulfill({ status: 503, json: { error: {
    code: "elm", kind: "adapter", message: "serial read failed: [Errno 6] Device not configured",
    status: "no_response", detail: {} } } }));
  await page.open("/modules");
  await page.getByRole("button", { name: "Scan everything" }).click();
  await page.getByText("The adapter was unplugged or stopped answering").waitFor();
  check(!/Errno|HTTP/.test(await page.locator("#view").innerText()),
    "an unplugged adapter is explained in plain words");
  await page.open("/");
  await page.locator("#check-run").click();
  await page.locator(".verdict").waitFor({ timeout: 30000 });
  check(!/Errno|Ready to drive/.test(await page.locator("#view").innerText()),
    "a check without its adapter is plain too, and never ready");
  await page.context().close();
}

async function live(page) {
  // On a real car the first read takes seconds. Here a job list says one is still
  // running, twice: Start has to wait for it, because the server would refuse.
  let asked = 0;
  await page.route("**/api/jobs", (route) => {
    asked += 1;
    return asked > 2 ? route.continue() : route.fulfill({ json: { jobs: [
      { id: "x", name: "obd-pids", state: "running", holds_bus: false }] } });
  });
  let early = false;
  page.on("request", (request) => {
    if (request.url().endsWith("/live/watch/start") && asked < 3) early = true;
  });
  await page.open("/live");
  await page.locator("#live-start").click();
  await page.locator(".chart-holder canvas").first().waitFor({ timeout: 15000 });
  check(!early && asked > 2, "Start waits for a short read instead of failing");
  await page.unroute("**/api/jobs");
  await page.waitForTimeout(2500);
  const inked = await page.locator(".chart-holder canvas").first().evaluate((canvas) => {
    const { data } = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height);
    const colours = new Set();
    for (let i = 0; i < data.length; i += 4) {
      if (data[i + 3] > 200) colours.add(`${data[i] >> 5},${data[i + 1] >> 5},${data[i + 2] >> 5}`);
    }
    return colours.size;
  });
  check(inked > 2, `the live chart draws lines (${inked} colours)`);
  await page.locator("#record-bar button", { hasText: "Stop" }).click();
  await page.locator("#live-start").waitFor();
  const option = page.locator("select:has(option[value]) option", { hasText: "recording" }).first();
  const session = await option.getAttribute("value").catch(() => null);
  await page.open(`/live?replay=${session}`);
  await page.locator(".banner", { hasText: "REPLAY" }).waitFor({ timeout: 10000 });
  check(true, "a stored session replays, and says it is a replay");
}

// Miles and Fahrenheit: a choice of this browser that every measured value follows.
async function usUnits(browser) {
  const page = await newPage(browser);
  await page.open("/settings");
  await page.locator("#units").selectOption("us");
  await page.locator("#units-save").click();
  await page.open("/settings");
  check(await page.locator("#units").inputValue() === "us", "the units are kept after a reload");
  const shown = await page.evaluate(async () => {
    const { measured, measuredText } = await import("/js/format.js");
    const { rangeFor } = await import("/js/vehicle.js");
    return JSON.stringify([measured(0, "degC"), measured(-40, "|C"), measured(100, "kph"),
      measured(160.9344, "kilometer"), measured(null, "degC"), measured(12.4, "volt"),
      measuredText(101, "kPa"), rangeFor("SPEED"), rangeFor("COOLANT_TEMP", "°F"),
      rangeFor("RPM")]);
  });
  check(shown === JSON.stringify([{ value: 32, unit: "°F" }, { value: -40, unit: "°F" },
    { value: 62.14, unit: "mph" }, { value: 100, unit: "mi" }, { value: null, unit: "°F" },
    { value: 12.4, unit: "V" }, "101 kPa", { min: 0, max: 150, unit: "mph", warn: 81 },
    { min: -40, max: 270, unit: "°F", warn: 212, redline: 226 },
    { min: 0, max: 7000, warn: 5500, redline: 6200, unit: "rpm" }]),
  `values and scales are converted, and only those (${shown})`);
  await page.open("/live");
  await page.locator("#live-start").click();
  const speed = page.locator('[data-signal="SPEED"] svg[aria-label*="mph"]');
  const coolant = page.locator('[data-signal="COOLANT_TEMP"] svg[aria-label*="°F"]');
  await page.waitForFunction(() => /: 1[6-9]\d/.test(document
    .querySelector('[data-signal="COOLANT_TEMP"] [aria-label]')?.getAttribute("aria-label") || ""),
  null, { timeout: 15000 });
  check(await speed.count() + await coolant.count() === 2,
    "the live gauges show mph and °F, and the coolant is near 190 °F");
  const saving = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export CSV" }).click();
  const csv = require("fs").readFileSync(await (await saving).path(), "utf8").split("\n")[0];
  check(/\(mph\)/.test(csv) && /\(°F\)/.test(csv), `the export names the units (${csv})`);
  await page.locator("#record-bar button", { hasText: "Stop" }).click();
  await page.locator("#live-start").waitFor();
  await page.open("/");
  await page.locator("#check-run").click();
  await page.getByRole("button", { name: "Show the conditions when it was stored" })
    .click({ timeout: 30000 });
  await page.getByText("31.07 mph").waitFor();
  check(!/km\/h|°C/.test(await page.locator("#view").innerText()), "the freeze frame is in mph");
  await page.open("/battery");
  await page.getByRole("button", { name: "Read the battery" }).click();
  await page.getByText("Coldest cell").waitFor({ timeout: 15000 });
  const battery = await page.locator(".grid--kpi").innerText();
  check(/°F/.test(battery) && !/°C/.test(battery), "the battery temperatures are in °F");
  check(!page.problems.length, `the units raise no error ${page.problems.join("; ")}`);
  await page.context().close();
}

async function assistant(page) {
  await page.open("/assistant");
  const box = await page.locator("#assistant-message").boundingBox();
  check(box && box.height > 30 && box.width > 200, "the assistant's message box is visible");
  // The testing provider answers without a network. It is set through the API: this
  // step is about the question, not about the settings form.
  await page.evaluate(() => fetch("/api/ai/config", { method: "PUT",
    headers: { "Content-Type": "application/json", "X-Pacifica-Request": "1" },
    body: JSON.stringify({ provider: "fake", model: "fake-1" }) }));
  await page.locator('.rail a[href="#/help"]').click();
  await page.locator('.rail a[href="#/assistant"]').click();
  await page.getByText("Model: fake-1").waitFor();
  const send = page.getByRole("button", { name: "Send", exact: true });
  await page.getByRole("button", { name: "Is the car all right for a trip?" }).click();
  await page.getByRole("button", { name: "Show what will be sent" }).click();
  const shown = page.locator("[role=dialog], dialog").filter({ hasText: "What will be sent" });
  await shown.getByText("comes from the check you ran on the Dashboard").waitFor();
  check((await shown.innerText()).includes("Pre-trip verdict"),
    "the preview holds the verdict of that check");
  await page.keyboard.press("Escape");
  const asked = page.waitForRequest(/tasks\/pretrip/);
  await send.click();
  check(Boolean((await asked).postDataJSON().checks?.readiness),
    "a trip question carries the results of the Dashboard's check");
  await page.locator(".bubble .verdict").waitFor();
  check(true, "the computed verdict is shown above the answer");

  // Send stays visible while the answer still arrives, but does nothing until it is done.
  await page.locator("form [type=submit]:enabled", { hasText: "Send" }).waitFor();
  const event = (name, data) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
  await page.route("**/api/ai/chat", (route) => route.fulfill({ contentType: "text/event-stream",
    body: event("meta", { context: "included", verdict: null, safety_flags: ["Active misfire"] })
      + event("token", { text: "All fine." })
      + event("warning", { code: "verdict_conflict" })
      + event("done", { finish_reason: "stop", total_tokens: 2, usd_estimate: null }) }));
  await page.locator("#assistant-message").fill("Is it fine?");
  await page.locator('.composer__input').press("Control+Enter");
  await page.getByText("more reassuring than the check").waitFor();
  const last = await page.locator(".bubble").last().innerText();
  check(last.includes("Active misfire"), "a warning the answer plays down is still shown");
  check(/unknown/.test(await page.locator(".meter").innerText()), "an unknown cost is not $0");
  await page.unroute("**/api/ai/chat");
  await savedConversations(page);
}

// Saved, opened again after leaving the screen, continued and deleted.
async function savedConversations(page) {
  const leaveAndReturn = async () => {
    await page.locator('.rail a[href="#/help"]').click();
    await page.locator('.rail a[href="#/assistant"]').click();
    await page.getByText("Model: fake-1").waitFor();
  };
  const savedButton = page.getByRole("button", { name: "Saved conversations" });
  const dialog = page.locator("[role=dialog]");
  await savedButton.click();
  await dialog.getByText("You can turn that on in Settings").waitFor();
  check(true, "with saving off, the list says how to turn it on");
  await page.keyboard.press("Escape");

  await page.evaluate(() => fetch("/api/ai/config", { method: "PUT",
    headers: { "Content-Type": "application/json", "X-Pacifica-Request": "1" },
    body: JSON.stringify({ persist_conversations: true }) }));
  await leaveAndReturn();
  await page.getByRole("button", { name: "Is the car all right for a trip?" }).click();
  await page.locator("#assistant-message").fill("Can I take the trip?");
  const send = page.getByRole("button", { name: "Send", exact: true });
  await send.click();
  await page.locator(".bubble .verdict").waitFor();
  await page.waitForFunction(() => !document.querySelector(".composer__input")
    .closest("form").querySelector("[type=submit]").disabled);
  await leaveAndReturn();
  check(await page.locator(".bubble").count() === 0, "the screen starts with a new conversation");

  await page.route("**/api/ai/conversations/*", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 500));
    await route.continue();
  });
  const loaded = page.waitForResponse(/conversations\/\w+/);
  await savedButton.click();
  await dialog.getByRole("button", { name: /^Can I take the trip/ }).click();
  await page.getByRole("button", { name: "New conversation" }).click();
  await loaded;
  await page.waitForTimeout(200);
  check(await page.locator(".bubble").count() === 0 && await savedButton.isEnabled(),
    "New conversation wins over a saved one that is still loading");
  await page.unroute("**/api/ai/conversations/*");

  const before = page.posts.length;
  await savedButton.click();
  await dialog.getByRole("button", { name: /^Can I take the trip/ }).click();
  await page.getByText("Saved conversation, last answered on").waitFor();
  check(await page.locator(".bubble").count() === 2, "a saved conversation opens again");
  check(/at that time/i.test(await page.locator(".bubble .verdict").innerText()),
    "with this tool's own verdict of that time beside the answer");
  check(page.posts.length === before, "opening one sends nothing");
  await page.locator("#assistant-message").fill("And tomorrow?");
  const asked = page.waitForRequest(/api\/ai\/chat/);
  await send.click();
  check(Boolean((await asked).postDataJSON().conversation_id), "the next question continues it");
  await page.waitForFunction(() => document.querySelectorAll(".bubble").length === 4
    && !document.querySelector(".composer [type=submit], form [type=submit]").disabled);
  await savedButton.click();
  await dialog.getByRole("button", { name: /^Delete "Can I take/ }).click();
  await page.locator("[role=dialog]").getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByText("No saved conversations").waitFor();
  check(await page.locator(".bubble").count() === 0, "deleting the open one clears the screen");
  await page.keyboard.press("Escape");
}

async function wrongVin(page) {
  await page.open("/capture");
  await page.getByLabel("VIN (optional)").fill("1C4RC1AA0MR000000");
  await page.getByRole("button", { name: "Start capture" }).click();
  await page.getByRole("button", { name: "Use the VIN I typed" }).waitFor({ timeout: 20000 });
  check(true, "a VIN that is not the car's stops the capture and asks which is right");
}

async function reports(page) {
  await page.open("/reports");
  await page.getByRole("button", { name: "Make the report" }).click();
  await page.locator("iframe.report-frame").waitFor({ timeout: 20000 });
  await page.frameLocator("iframe.report-frame").getByText("DEMO.").waitFor();
  check(true, "a new report opens on the screen");
  await page.getByRole("button", { name: "One page for a mechanic" }).click();
  await page.getByLabel("What do you notice?").fill("Shakes <b>when</b> cold. ".repeat(12));
  await page.getByLabel("Odometer").fill("48,200 miles");
  await page.getByRole("button", { name: "Print or save" }).click();
  await page.locator(".toast", { hasText: "Put on the page first" }).waitFor();
  await page.getByRole("button", { name: "Full report" }).click();
  await page.getByRole("button", { name: "One page for a mechanic" }).click();
  check(await page.getByLabel("Odometer").inputValue() === "48,200 miles",
    "typed text survives a look at the full report");
  await page.getByRole("button", { name: "Put on the page" }).click();
  await page.frameLocator("iframe.report-frame").getByText("Shakes <b>when</b> cold.").waitFor();
  // Printing is replaced: a real print dialog cannot be answered here.
  await page.locator("iframe.report-frame").evaluate((frame) => {
    frame.contentWindow.print = () => { window.printed = true; };
  });
  await page.getByRole("button", { name: "Print or save" }).click();
  check(await page.evaluate(() => window.printed === true), "text on the page can be printed");
  const sheet = await page.context().newPage();
  await sheet.goto(new URL(await page.locator("iframe.report-frame").getAttribute("src"), BASE).href);
  const pdf = (await sheet.pdf({ format: "Letter" })).toString("latin1");
  check(pdf.match(/\/Type\s*\/Page\b/g).length === 1, "the summary prints on one page");
  await sheet.close();
  const pair = await page.getByLabel(/^(Earlier|Later) scan$/).evaluateAll((all) =>
    all.map((node) => node.selectedOptions[0].textContent));
  check(pair.length === 2 && pair.every((text) => !/Engine codes|Choose/.test(text)),
    `the scans offered for comparing read the modules: ${pair.join(" / ")}`);
}

// While a stream runs the top bar is at its fullest, and Stop must still be reachable.
async function phoneStop(browser) {
  const page = await newPage(browser, { viewport: { width: 390, height: 844 } });
  await page.open("/live");
  await page.locator("#live-start").click();
  await page.locator("#stop-btn:enabled").waitFor();
  const box = await page.locator("#stop-btn").boundingBox();
  check(box.x >= 0 && box.x + box.width <= 390, "Stop stays on a phone screen while a stream runs");
  await page.locator("#stop-btn").click();
  await page.locator("#stop-btn:disabled").waitFor();
  await page.context().close();
}

async function focus(browser) {
  const page = await newPage(browser, { viewport: { width: 390, height: 844 } });
  await page.open("/");
  await page.locator("#menu-toggle").click();
  const inRail = () => page.evaluate(() => Boolean(document.activeElement.closest(".rail")));
  check(await inRail(), "opening the phone menu moves focus into it");
  await page.keyboard.press("Escape");
  check(!(await inRail()), "Escape closes the phone menu and gives focus back");
  await page.locator("#menu-toggle").click();
  await page.locator('.rail a[href="#/modules"]').click();
  await page.waitForFunction(() => document.activeElement?.tagName === "H1");
  check(true, "opening a screen moves focus to its heading");
  await page.open("/db");
  await page.locator("[role=tab]").first().focus();
  await page.keyboard.press("ArrowRight");
  check(await page.evaluate(() => document.activeElement.getAttribute("aria-selected") === "true"),
    "arrow keys move between the database tabs");
  await page.context().close();
}

(async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "pacifica-smoke-"));
  if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true });
  const server = await startServer(home);
  const browser = await chromium.launch();
  const step = async (name, run) => {
    try { await run(); } catch (error) { check(false, `${name}: ${error.message.split("\n")[0]}`); }
  };
  try {
    const page = await newPage(browser);
    await step("links", () => linksOnlyPrefill(browser));
    for (const [name, run] of Object.entries({ dashboard, raw, live, reports, assistant, wrongVin })) {
      await step(name, () => run(page));
    }
    check(!page.problems.length, `no console errors while using it ${page.problems.join("; ")}`);
    for (const run of [modules, scanProgress, reconnected, leaveDuringCheck, leaveDuringScan,
      leaveDuringCapture, oneLatestScan,
      stoppedWithoutVin, radioWithoutCodes, usUnits, unplugged]) {
      await step(run.name, () => run(browser));
    }
    await step("phone battery", () => phoneBattery(browser));
    await step("phone stop", () => phoneStop(browser));
    await step("focus", () => focus(browser));
    await Promise.all([[1440, false], [1440, true], [390, false], [390, true]].map(([width, dark]) =>
      step(`${width}px`, () => everyScreen(browser, { width, dark }))));
  } finally {
    await browser.close();
    server.kill();
    fs.rmSync(home, { recursive: true, force: true });
  }
  console.log(failures.length ? `${failures.length} check(s) failed` : "all browser checks passed");
  process.exitCode = failures.length ? 1 : 0;
})();
