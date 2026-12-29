// Takes the pictures in docs/images/ again. No car, no network, no real data.
//
//   uv sync --extra web
//   node tools/screenshots/take.js            (needs `playwright` where node can find it)
//   node tools/screenshots/take.js battery    only the pictures whose name has "battery"
//
// Each picture gets a demo server of its own with a throw-away data folder, so none shows
// what another one did. Chromium writes the WebP files, so no image tool is needed.
// OUT=dir writes somewhere else.

const { execFile, spawn } = require("child_process");
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const { promisify } = require("util");
const { chromium } = require("playwright");

const ROOT = path.resolve(__dirname, "../..");
const OUT = path.resolve(process.env.OUT || path.join(ROOT, "docs/images"));
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
const ONLY = process.argv[2] || "";
const QUALITY = 0.8;
const AT_ONCE = 3;

const DESKTOP = { viewport: { width: 1280, height: 860 }, deviceScaleFactor: 2 };
const PHONE = { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true,
  hasTouch: true };

const press = (page, name) => page.getByRole("button", { name, exact: true }).first().click();
const card = (page, title) => page.locator(".card", {
  has: page.getByRole("heading", { name: title, exact: true }) }).first();
// Puts an element just below the top bar.
const show = (locator) => locator.evaluate((node) => {
  const bar = document.querySelector(".topbar").getBoundingClientRect().bottom;
  window.scrollBy({ top: node.getBoundingClientRect().top - bar - 16, behavior: "instant" });
});

async function check(page) {
  await page.locator("#check-run").click();
  await page.locator(".verdict").waitFor();
  await page.locator("#check-run:enabled").waitFor();
}
async function battery(page) {
  await press(page, "Read the battery");
  await page.locator(".batt-chart").first().waitFor();
}
async function live(page) {
  await page.locator("#live-start").click();
  await page.waitForTimeout(12000);     // enough readings for a line in the chart
  await show(card(page, "Values"));
}

// The built-in testing provider: it answers without a network, with canned text.
async function assistant(page, config = {}) {
  await check(page);
  await page.evaluate(async (body) => (await import("/js/api.js")).put("/api/ai/config", body),
    { provider: "fake", model: "fake-1", ...config });
  await page.locator('.rail a[href="#/assistant"]').click();
  await page.getByText("Model: fake-1").waitFor();
}
async function ask(page, suggestion) {
  await press(page, suggestion);
  await press(page, "Send");
  await page.locator(".bubble--assistant").waitFor();
  await page.locator('form [type="submit"]:enabled').waitFor();
}

// name, screen, what to do there. The demo car answers at once, so a step is short.
const SHOTS = [
  { name: "dashboard", screen: "/", act: check },
  { name: "dashboard-dark", screen: "/", dark: true, act: check },
  { name: "dashboard-phone", screen: "/", phone: true, act: check },
  { name: "live", screen: "/live", act: live },
  { name: "modules", screen: "/modules", act: async (page) => {
    await press(page, "Scan everything");
    await page.locator("#module-tree details").first().waitFor();
    await page.locator("#scan-cancel:disabled").waitFor();
    await show(card(page, "Modules"));
  } },
  { name: "repairs", screen: "/repairs", act: async (page) => {
    await page.getByLabel("What are you repairing?").fill("Misfire: new ignition coils");
    await press(page, "Start the repair");
    await press(page, "Check the result");
    await page.locator(".card .verdict__word").waitFor();
    await show(card(page, "Result"));
  } },
  { name: "mechanic-page", screen: "/reports", act: async (page) => {
    await press(page, "Make the report");
    await press(page, "One page");
    const frame = page.locator("iframe.report-frame");
    await page.frameLocator("iframe.report-frame").getByText("P0300").first().waitFor();
    await show(frame);
  } },
  { name: "dids", screen: "/dids", act: async (page) => {
    await press(page, "Read the selected ones");
    await card(page, "Results").getByText("F190").first().waitFor();
  } },
  { name: "battery", screen: "/battery", act: async (page) => {
    await battery(page);
    await show(page.locator(".verdict"));
  } },
  { name: "battery-phone", screen: "/battery", phone: true, act: battery },
  { name: "capture", screen: "/capture", act: async (page) => {
    await press(page, "Start capture");
    await page.getByRole("link", { name: "Make a report" }).waitFor();
  } },
  { name: "database", screen: "/db" },
  { name: "assistant", screen: "/", act: async (page) => {
    await assistant(page);
    await ask(page, "Is the car all right for a trip?");
    await page.locator(".bubble .verdict").waitFor();
    await show(card(page, "Conversation"));
  } },
  { name: "assistant-saved", screen: "/", act: async (page) => {
    await assistant(page, { persist_conversations: true });
    for (const question of ["Explain the codes on this car", "Is the car all right for a trip?"]) {
      await ask(page, question);
      await press(page, "New conversation");
    }
    await press(page, "Saved conversations");
    await page.locator(".saved__row").nth(1).waitFor();
  } },
  { name: "raw", screen: "/raw", act: async (page) => {
    await page.locator("#raw-command").fill("22F190");
    await press(page, "Send");
    await page.locator(".code-block").first().waitFor();
  } },
  { name: "security", screen: "/security?module=744&bus=can-c", act: async (page) => {
    await page.getByLabel("Variant (optional)").fill("64");
    await press(page, "Explain");
    await page.getByText("resolved", { exact: true }).waitFor();
  } },
  { name: "writes", screen: "/writes?module=7E0&bus=can-c&did=F190&data=00", writes: true,
    act: async (page) => {
      await press(page, "Preview");
      await page.getByRole("button", { name: "Confirm and send" }).waitFor();
    } },
  { name: "settings", screen: "/settings" },
];
const TUI = ["tui-check", "tui-codes", "tui-help"];

function freePort() {
  return new Promise((resolve, reject) => {
    const probe = net.createServer().on("error", reject);
    probe.listen(0, "127.0.0.1", () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

// The user's own database, key or provider settings must not reach a picture.
const cleanEnv = (home) => ({ ...Object.fromEntries(Object.entries(process.env)
  .filter(([name]) => !/^PACIFICA_OBD_|_API_KEY$/.test(name))), PACIFICA_OBD_HOME: home });

async function withServer(flags, use) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "pacifica-shots-"));
  const port = await freePort();
  const server = spawn(PYTHON, ["-m", "pacifica_obd.web", "--demo", "--port", String(port), ...flags],
    { cwd: ROOT, env: cleanEnv(home), stdio: ["ignore", "pipe", "pipe"] });
  const gone = new Promise((resolve) => { server.once("close", resolve); });
  let log = "";
  for (const pipe of [server.stdout, server.stderr]) pipe.on("data", (chunk) => { log += chunk; });
  const base = `http://127.0.0.1:${port}`;
  try {
    for (let attempt = 0; ; attempt += 1) {
      if (server.exitCode !== null || attempt > 200) throw new Error(`no server:\n${log}`);
      try { if ((await fetch(`${base}/api/health`)).ok) break; } catch { /* not up yet */ }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    await use(base);
  } finally {
    server.kill();
    await gone;
    fs.rmSync(home, { recursive: true, force: true });
  }
}

async function save(browser, png, name) {
  const page = await browser.newPage();
  const data = await page.evaluate(async ({ source, quality }) => {
    const image = new Image();
    image.src = source;
    await image.decode();
    const canvas = Object.assign(document.createElement("canvas"),
      { width: image.width, height: image.height });
    canvas.getContext("2d").drawImage(image, 0, 0);
    return canvas.toDataURL("image/webp", quality);
  }, { source: `data:image/png;base64,${png.toString("base64")}`, quality: QUALITY });
  await page.close();
  if (!data.startsWith("data:image/webp")) throw new Error("this browser cannot write WebP");
  const webp = Buffer.from(data.split(",")[1], "base64");
  fs.writeFileSync(path.join(OUT, `${name}.webp`), webp);
  console.log(`${name}.webp  ${Math.round(webp.length / 1024)} KB (PNG: ${
    Math.round(png.length / 1024)} KB)`);
}

async function webShot(browser, { name, screen, act, dark, phone, writes }) {
  await withServer(writes ? ["--allow-writes"] : [], async (base) => {
    const context = await browser.newContext({ ...(phone ? PHONE : DESKTOP), locale: "en-US",
      timezoneId: "UTC", colorScheme: dark ? "dark" : "light", reducedMotion: "reduce" });
    const page = await context.newPage();
    page.setDefaultTimeout(30000);
    await page.goto(`${base}/#${screen}`);
    await page.locator("#view h1").first().waitFor();
    await page.waitForTimeout(500);     // let the first loads land
    if (act) await act(page);
    await page.waitForTimeout(500);
    await save(browser, await page.screenshot(), name);
    await context.close();
  });
}

async function tuiShots(browser, names) {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), "pacifica-shots-"));
  try {
    await promisify(execFile)(PYTHON, [path.join(__dirname, "tui.py"), folder],
      { cwd: ROOT, env: cleanEnv(folder) });
    const context = await browser.newContext({ viewport: { width: 1400, height: 900 },
      deviceScaleFactor: 1.5 });
    await context.route(/^https?:/, (route) => route.abort());   // the SVG names a web font
    for (const name of names) {
      const page = await context.newPage();
      await page.setContent(`<style>body{margin:0}svg{display:block;width:1400px}</style>${
        fs.readFileSync(path.join(folder, `${name}.svg`), "utf8")}`);
      await save(browser, await page.locator("svg").first().screenshot({ omitBackground: true }), name);
    }
    await context.close();
  } finally {
    fs.rmSync(folder, { recursive: true, force: true });
  }
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const jobs = SHOTS.filter(({ name }) => name.includes(ONLY))
    .map((shot) => [shot.name, (browser) => webShot(browser, shot)]);
  const tui = TUI.filter((name) => name.includes(ONLY));
  if (tui.length) jobs.push(["tui", (browser) => tuiShots(browser, tui)]);
  if (!jobs.length) throw new Error(`no picture has "${ONLY}" in its name`);
  const browser = await chromium.launch();
  const failed = [];
  await Promise.all(Array.from({ length: AT_ONCE }, async () => {
    while (jobs.length) {
      const [name, take] = jobs.shift();
      await take(browser).catch((error) => { failed.push(name); console.error(`${name}: ${error}`); });
    }
  }));
  await browser.close();
  if (failed.length) { console.error(`not taken: ${failed.join(", ")}`); process.exitCode = 1; }
})();
