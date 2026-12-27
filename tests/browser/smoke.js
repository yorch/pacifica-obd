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
const SCREENS = ["/", "/live", "/modules", "/battery", "/dids", "/capture", "/raw", "/security",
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

async function modules(page) {
  await page.open("/modules");
  await page.getByRole("button", { name: "Find modules" }).click();
  await page.locator("#module-tree details").first().waitFor({ timeout: 30000 });
  await page.locator("#scan-cancel:disabled").waitFor({ timeout: 30000 });
  const tree = await page.locator("#module-tree").innerText();
  check(/not read/i.test(tree) && !/no codes/i.test(tree), "modules say their codes are not read yet");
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

  await send.waitFor();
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
  check(true, "a new report opens on the screen");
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
    for (const [name, run] of Object.entries({ dashboard, raw, modules, live, reports, assistant, wrongVin })) {
      await step(name, () => run(page));
    }
    check(!page.problems.length, `no console errors while using it ${page.problems.join("; ")}`);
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
