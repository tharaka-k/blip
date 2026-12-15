// Takes the README screenshots in docs/ from the sample world (tests/sample_world.py), never real sessions.
//   PLAYWRIGHT_CORE=/path/to/node_modules/playwright-core node tests/shots.mjs
// Set OUT=<folder> to write them somewhere else first.
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const HERE = path.dirname(fileURLToPath(import.meta.url));
const PORT = 8796, URL = `http://localhost:${PORT}/`;
const OUT = process.env.OUT || path.join(HERE, "..", "docs");
fs.mkdirSync(OUT, { recursive: true });

const world = spawn("python3", [path.join(HERE, "sample_world.py"), String(PORT)], { stdio: ["ignore", "pipe", "inherit"] });
await new Promise((ok, fail) => {
  world.stdout.on("data", d => { if (String(d).includes("Sample Blip")) ok(); });
  setTimeout(() => fail(new Error("sample world did not start")), 10000);
});

const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", headless: true });
const page = await browser.newPage({ viewport: { width: 1360, height: 860 }, deviceScaleFactor: 1 });
const go = async hash => { await page.goto(URL + hash); await page.reload(); await page.waitForTimeout(1500); };
const shot = name => page.screenshot({ path: path.join(OUT, name) });

try {
  await go("#/");
  await shot("home.png");

  await go("#/p/shop");
  await page.screenshot({ path: path.join(OUT, "project.png"), fullPage: true });

  await page.click("[data-ptab=ctx]");
  await page.waitForTimeout(800);
  await page.screenshot({ path: path.join(OUT, "context.png"), fullPage: true });
  await page.click("[data-ptab=bots]");
  await page.waitForTimeout(300);

  await page.locator(`.card`).first().click();
  await page.waitForTimeout(1200);
  await shot("chat.png");

  await page.setViewportSize({ width: 1500, height: 820 });
  await go("#/flow/discount");
  await page.locator('[data-edge="t-c"] .hit').dispatchEvent("pointerdown");
  await page.waitForTimeout(400);
  await shot("workflow.png");
  await go("#/flow/draft");
  await page.locator('[data-fxtpl="0"]').click();
  await page.waitForTimeout(300);
  await shot("workflow-new.png");
  await page.setViewportSize({ width: 1360, height: 860 });

  await go("#/map");
  await page.screenshot({ path: path.join(OUT, "map.png"), fullPage: true });

  await go("#/ask");
  await shot("ask.png");
  console.log("Screenshots saved in " + OUT);
} finally {
  await browser.close();
  world.kill();
}
