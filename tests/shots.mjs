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
// Live: what the hooks would say while bots work (sample sessions from sample_world.py).
const sid = n => `${n.toString(16).padStart(8, "0")}-aaaa-4aaa-8aaa-${n.toString(16).padStart(12, "0")}`;
const hook = (ev, n, extra = {}) => fetch(URL + "api/hook", { method: "POST", headers: { "X-Blip": "1" },
  body: JSON.stringify({ hook_event_name: ev, session_id: sid(n), cwd: "/tmp", ...extra }) });
async function liveDemo() {
  await fetch(URL + "api/live-set", { method: "POST", headers: { "X-Blip": "1" }, body: JSON.stringify({ on: true }) });  // the sample home's settings
  await hook("UserPromptSubmit", 4);
  const steps = [["Read", { file_path: "/w/shop/pages/product.tsx" }], ["Grep", { pattern: "<img" }], ["Edit", { file_path: "/w/shop/pages/product.tsx" }],
    ["Bash", { command: "npm run build" }], ["Edit", { file_path: "/w/shop/lib/images.ts" }], ["Bash", { command: "npm test" }], ["Bash", { command: "npx lighthouse --preset=mobile" }]];
  for (const [i, [tool, input]] of steps.entries()) {
    await hook("PreToolUse", 4, { tool_name: tool, tool_input: input, tool_use_id: "s" + i });
    if (i < steps.length - 1) await hook(i === 5 ? "PostToolUseFailure" : "PostToolUse", 4, { tool_use_id: "s" + i, duration_ms: i === 3 ? 38000 : 400 });
  }
  await hook("PreToolUse", 12, { tool_name: "Bash", tool_input: { command: "pytest -q tests/test_discount.py" } });
  await hook("PreToolUse", 1, { tool_name: "Edit", tool_input: { file_path: "/w/novel/chapter-07.md" } });
  await hook("SubagentStart", 1); await hook("SubagentStart", 1);
}

try {
  await liveDemo();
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

  // a background bot asks for permission while the page is open: the ask waits in the tray
  await page.keyboard.press("Escape");
  hook("PermissionRequest", 5, { tool_name: "Edit", tool_input: { file_path: "/w/shop/checkout/total.ts",
    old_string: "total = subtotal - discount;\nreturn total + shipping;", new_string: "total = subtotal + shipping;\nreturn total - discount;" },
    permission_suggestions: [{ type: "addRules", rules: [{ toolName: "Edit" }], behavior: "allow", destination: "session" }] })
    .catch(() => {});  // it waits for an answer until the sample world stops
  await page.waitForTimeout(1200);
  await page.evaluate(() => openDrawer(document.querySelector('.card[data-id^="00000004"]').dataset.id));
  await page.waitForTimeout(1200);
  await shot("live.png");
  await page.keyboard.press("Escape");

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

  await go("#/u");
  await page.locator('[data-uni="reviewer"]').click();
  await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(OUT, "universal.png"), fullPage: true });

  // keys: a bot copied from the Reviewer, in a project that limits Chrome and Gmail
  await go("#/p/shop");
  await page.evaluate(() => openDrawer(document.querySelector('.card[data-id^="00000005"]').dataset.id));
  await page.waitForTimeout(1200);
  await page.click("#dKeys");
  await page.waitForTimeout(400);
  await shot("keys.png");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");

  await go("#/ask");
  await shot("ask.png");
  console.log("Screenshots saved in " + OUT);
} finally {
  await browser.close();
  world.kill();
}
