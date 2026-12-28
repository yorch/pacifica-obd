// The expert screens: what they say about a key, a write or a battery search, and that
// nothing stale can be sent. Demo server with writes on; some answers are made up here
// because the demo car never locks a module.
//
//   node tests/browser/guards.js           (PORT overrides 8812)

const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { chromium } = require("playwright");

const ROOT = path.resolve(__dirname, "../..");
const PORT = process.env.PORT || "8812";
const BASE = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");

let failed = 0;
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failed += 1;
}

async function startServer(home) {
  const clean = Object.fromEntries(Object.entries(process.env)
    .filter(([name]) => !name.startsWith("PACIFICA_OBD_")));
  const server = spawn(PYTHON, ["-m", "pacifica_obd.web", "--demo", "--allow-writes", "--port", PORT],
    { cwd: ROOT, env: { ...clean, PACIFICA_OBD_HOME: home }, stdio: "ignore" });
  for (let attempt = 0; attempt < 100 && server.exitCode === null; attempt += 1) {
    try { if ((await fetch(`${BASE}/api/health`)).ok) return server; } catch { /* not up yet */ }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  server.kill();
  throw new Error("the server did not start");
}

async function open(browser, screen) {
  const page = await (await browser.newContext()).newPage();
  page.setDefaultTimeout(8000);
  page.sent = [];
  page.problems = [];
  page.on("pageerror", (error) => page.problems.push(error.message));
  page.on("request", (request) => {
    if (/\/(unlock|confirm)$/.test(new URL(request.url()).pathname)) page.sent.push(request.url());
  });
  await page.goto(`${BASE}/#${screen}`);
  await page.locator("#view h1").first().waitFor();
  return page;
}

const answer = (page, url, body) => page.route(url, (route) => route.fulfill({
  status: 200, contentType: "application/json", body: JSON.stringify(body) }));
const cardOf = (page, title) => page.locator(".card", { hasText: title });

const RESOLVED = { algorithm: "demo_algo", candidates: [{ algorithm: "demo_algo", selectors: [] }],
  ignored_ids: { device_id: "11871" }, module: "744", bus: "can-c", level: 1, seed: null, key: null,
  request: null, confirm_token: null, sent: false };

async function preview(browser, body) {
  const page = await open(browser, "/security?module=744&bus=can-c");
  await answer(page, "**/api/security/preview", { ...RESOLVED, ...body });
  await page.getByRole("button", { name: "Preview key" }).click();
  const card = cardOf(page, "3. Preview the key");
  await card.locator(".loading, .state--loading").waitFor({ state: "hidden" }).catch(() => {});
  await page.waitForTimeout(200);
  return { page, card, text: await card.innerText() };
}

async function lockout(browser) {
  const locked = await preview(browser, { status: "negative", nrc: "37", raw: "7F2737",
    nrc_text: "the lockout delay has not expired yet" });
  check(/locked for now/.test(locked.text) && !/algorithm/i.test(locked.text.replace(/computes.*/, "")),
    "a locked module is shown as locked, not as an algorithm problem");
  check(/No key was sent/.test(locked.text), "it says that no key was sent");
  const silent = await preview(browser, { status: "no_response" });
  check(/did not answer/.test(silent.text) && !/may have taken effect/.test(silent.text),
    "a silent module at the seed step is not an unknown outcome");
  const unlocked = await preview(browser, { status: "already_unlocked", unlocked: true });
  check(/already unlocked/.test(unlocked.text), "an unlocked module is shown as unlocked");
}

async function staleKey(browser) {
  const { page, card, text } = await preview(browser, { status: "preview", seed: "11", key: "22",
    request: "270222", confirm_token: "t", expires_in_s: 30 });
  check(/744/.test(text), "the previewed key names its module");
  await page.getByLabel("Level (odd number)").fill("3");
  check(!(await card.getByRole("button", { name: "Confirm and send" }).count()),
    "editing the form drops the previewed key");
  check(!page.sent.length && !page.problems.length, `nothing was sent ${page.problems.join("; ")}`);
}

async function ignoredIds(browser) {
  const page = await open(browser, "/security?module=744&bus=can-c");
  await answer(page, "**/api/security/explain", { ...RESOLVED, status: "resolved", ecu: "ORC",
    request_id: "744" });
  await page.getByRole("button", { name: "Explain" }).click();
  await page.getByText("device id 11871").waitFor();
  check(true, "an id that was not used for the choice is named");
}

async function expiredWrite(browser) {
  const page = await open(browser, "/writes?module=7E0&bus=can-c&did=F190&data=00");
  await answer(page, "**/api/writes/write-did", { module: "7E0", bus: "can-c",
    request: "2EF19000", response_id: "7E8", confirm_token: "t", expires_in_s: 2 });
  const card = cardOf(page, "Write a value (0x2E)");
  await card.getByRole("button", { name: "Preview" }).click();
  await card.getByRole("button", { name: "Confirm and send" }).click();
  await page.locator(".modal").waitFor();
  await page.locator(".modal").waitFor({ state: "detached" });
  const text = await card.innerText();
  check(/Expired\. Nothing was sent/.test(text), "an expired write closes its dialog and says so");
  check(!page.sent.length, "an expired write is not sent");
}

// The whole repair: first scan, clear, second scan, result. Leaves the screen meanwhile.
async function repair(browser) {
  const page = await open(browser, "/repairs");
  page.setDefaultTimeout(30000);
  await page.getByLabel("What are you repairing?").fill("Misfire <b>");
  await page.getByRole("button", { name: "Start the repair" }).click();
  await page.locator("h1", { hasText: "Misfire <b>" }).waitFor();
  await page.goto(`${BASE}/#/help`);
  await page.goto(`${BASE}/#/`);
  await page.locator(".banner", { hasText: "Repair in progress" }).getByText("Open").click();
  await page.getByRole("button", { name: "Check the result" }).waitFor();
  check(true, "the first scan goes on while another screen is open");

  await page.locator("summary", { hasText: "Clear the engine codes" }).click();
  await page.getByRole("button", { name: "Review the codes to clear" }).click();
  await page.getByText("This is what would be erased").waitFor();
  check(/P0300/.test(await cardOf(page, "2. Do the work").innerText()), "the codes are listed first");
  check(!page.sent.length, "reviewing clears nothing");
  await page.getByRole("button", { name: "Confirm and send" }).click();
  const commit = page.locator(".modal .btn--commit");
  check(await commit.isDisabled(), "clearing needs a typed confirmation");
  await page.locator(".modal input").fill("CLEAR");
  await commit.click();
  await page.getByText("The car confirmed that it cleared").waitFor();
  check(page.sent.length === 1, "the clear is sent exactly once");
  check(!(await page.getByRole("button", { name: "Review the codes to clear" }).count()),
    "it cannot be cleared again before the result is checked");

  await page.getByRole("button", { name: "Check the result" }).click();
  await page.locator(".card .verdict__word").waitFor();
  const text = await cardOf(page, "Result").first().innerText();
  check(/still there/.test(text) && /Self-tests not finished/i.test(text) && !/fixed/i.test(text),
    "the result names what is left and does not say fixed");
  if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/repair.png`, fullPage: true });
  await page.getByRole("button", { name: "One page for a mechanic" }).click();
  await page.frameLocator("iframe.report-frame").getByText("Repair: Misfire <b>").waitFor();
  if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/page.png`, fullPage: true });
  await page.goBack();
  await page.getByRole("button", { name: "Close repair" }).click();
  await page.locator(".modal").getByRole("button", { name: "Close repair" }).click();
  await page.getByRole("button", { name: "Open again" }).waitFor();
  check(!page.problems.length, `a repair works from start to end ${page.problems.join("; ")}`);
}

async function batteryGuesses(browser) {
  const page = await open(browser, "/battery");
  const value = (id) => page.locator(`#${id}`).inputValue();
  await page.locator("#batt-soc-did").fill("F40E");
  await page.locator("#batt-temp-did").fill("F40F");
  let asked = null;
  await page.route("**/api/battery/sweep", (route) => {
    asked = route.request().postDataJSON();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      module: "7E7", bus: asked.bus, plan: { count: 3 }, answered: 1, candidates: {},
      dids: [{ did: "F200", status: "ok", hex: "00", verdict: null },
        { did: "F201", status: "negative", verdict: null },
        { did: "F202", status: "no_response", verdict: null }],
      preset: { available: true, confidence: {}, notes: [], preset: { cells_did: "F40C", count: 96,
        scale: 1, pack_voltage_did: null, soc_did: null, temp_did: null } } }) });
  });
  const search = page.getByRole("button", { name: "Search", exact: true });
  await search.click();
  await page.getByText("refused · 1 DID").waitFor();
  check(true, "a refused identifier is not called silent");
  await page.getByRole("button", { name: "Fill the form with the best guesses" }).click();
  check(await value("batt-cells-did") === "F40C", "a found address fills the form");
  check(await value("batt-soc-did") === "F40E" && await value("batt-temp-did") === "F40F",
    "an address the search did not find is kept");
  await page.locator("#batt-sweep-module").fill("783");
  await page.locator("#batt-sweep-module").blur();
  await page.waitForFunction(() => document.querySelector("#batt-sweep-bus").value === "can-ihs");
  await search.click();
  await page.waitForFunction(() => !document.querySelector("#batt-sweep-cancel")
    || document.querySelector("#batt-sweep-cancel").disabled);
  check(asked.bus === "can-ihs", "a known module is searched on its own network");
  check(await page.getByRole("button", { name: "Fill the form with the best guesses" }).isDisabled(),
    "guesses from another network cannot fill the battery form");
}

(async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "pacifica-guards-"));
  const server = await startServer(home);
  const browser = await chromium.launch();
  try {
    const step = async ([name, run]) => {
      try { await run(browser); } catch (error) {
        check(false, `${name}: ${error.message.split("\n")[0]}`);
      }
    };
    await Promise.all(Object.entries({ lockout, staleKey, ignoredIds, expiredWrite,
      batteryGuesses }).map(step));
    await step(["repair", repair]);     // needs the adapter for itself
  } finally {
    await browser.close();
    server.kill();
    fs.rmSync(home, { recursive: true, force: true });
  }
  console.log(failed ? `${failed} check(s) failed` : "all guard checks passed");
  process.exitCode = failed ? 1 : 0;
})();
