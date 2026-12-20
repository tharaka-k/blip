// Clicks through Blip's page in a headless Chrome against the fake world (tests/world.py).
// Needs playwright-core and Chrome or Chromium:
//   PLAYWRIGHT_CORE=/path/to/node_modules/playwright-core node tests/ui_test.mjs
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const HERE = path.dirname(fileURLToPath(import.meta.url));
const PORT = 8797, URL = `http://localhost:${PORT}/`;
const S_PHYS = "11111111-1111-4111-8111-111111111111", S_WAIT = "33333333-3333-4333-8333-333333333333";
const SHOTS = process.env.SHOTS || path.join(HERE, "..", ".ui-shots");
fs.mkdirSync(SHOTS, { recursive: true });

// ----- the fake world -----
const world = spawn("python3", [path.join(HERE, "world.py"), String(PORT)], { stdio: ["ignore", "pipe", "inherit"] });
const home = await new Promise((ok, fail) => {
  world.stdout.on("data", d => { const m = /fake home (\S+)\)/.exec(String(d)); if (m) ok(m[1]); });
  setTimeout(() => fail(new Error("world did not start")), 10000);
});
const root = path.dirname(home), stateDir = path.join(root, "state");
const config = () => JSON.parse(fs.readFileSync(path.join(home, ".config/blip/config.json"), "utf8"));
// Calls to the fake tools. Without the flags that hand out keys (Chrome, web lookups, connections), unless raw.
const KEY_FLAGS = ["--disallowedTools", "--allowedTools", "--settings", "--append-system-prompt"];
const nokeys = argv => { const out = []; let rest = false;
  for (let i = 0; i < argv.length; i++) {
    if (!rest && KEY_FLAGS.includes(argv[i])) { i++; continue; }
    if (!rest && (argv[i] === "--chrome" || argv[i] === "--no-chrome")) continue;
    out.push(argv[i]); if (argv[i] === "--") rest = true;
  } return out; };
const calls = (raw = false) => fs.readFileSync(path.join(stateDir, "calls.jsonl"), "utf8").split("\n").filter(Boolean).map(JSON.parse)
  .filter(c => c.argv[0] !== "agents").map(c => raw || c.tool !== "claude" ? c : { ...c, argv: nokeys(c.argv) });
const clearCalls = () => fs.writeFileSync(path.join(stateDir, "calls.jsonl"), "");
const setState = kw => { const f = path.join(stateDir, "state.json"); fs.writeFileSync(f, JSON.stringify({ ...JSON.parse(fs.readFileSync(f, "utf8")), ...kw })); };

// ----- tiny test runner -----
const results = [];
let savedConfig = null;
const errors = [];
async function check(name, fn) {
  clearCalls();
  try { await fn(); results.push(["ok", name]); console.log("  ok   " + name); }
  catch (e) {
    results.push(["FAIL", name, e.message]); console.log("  FAIL " + name + "\n       " + e.message.split("\n")[0]);
    await page.screenshot({ path: path.join(SHOTS, "FAIL-" + results.length + ".png") }).catch(() => {});
  }
}
const assert = (c, msg) => { if (!c) throw new Error(msg); };
const until = async (fn, msg, ms = 6000) => {
  const end = Date.now() + ms;
  for (;;) { const v = await fn(); if (v) return v; if (Date.now() > end) throw new Error("timed out: " + msg); await new Promise(r => setTimeout(r, 100)); }
};

const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", headless: true });
const page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
page.on("pageerror", e => errors.push("page error: " + e.message));
// 400s are expected: some steps test error messages on purpose.
page.on("console", m => { if (m.type() === "error" && !m.text().includes("status of 400")) errors.push("console: " + m.text()); });
page.on("dialog", d => { errors.push("unexpected dialog: " + d.message()); d.dismiss(); });
const post = (action, body) => fetch(URL + "api/" + action, { method: "POST", headers: { "X-Blip": "1" }, body: JSON.stringify(body) }).then(r => r.json());
const toast = () => page.locator("#toast").textContent();
// Each visit starts on a project's Bots tab (the open tab is remembered in localStorage).
const go = async hash => { await page.goto(URL + hash); await page.evaluate(() => localStorage.removeItem("blip:ptabs")); await page.reload(); await page.waitForTimeout(700); };
// A bot's buttons live in the card that shows when you point at it.
const act = async (card, a) => { await card.hover(); await card.locator(`[data-a=${a}]`).click(); };
const tab = async k => { await page.click(`[data-ptab=${k}]`); await page.waitForTimeout(100); };

try {
  await check("home shows one lead bot and the name for each project, nothing else", async () => {
    await go("#/");
    const blocks = page.locator(".block.leadblock:not(.new)");
    assert(await blocks.count() === 2, "expected 2 project blocks, got " + await blocks.count());
    for (let i = 0; i < 2; i++) {
      const b = blocks.nth(i);
      assert(await b.locator(".bot").count() === 1, "block should show exactly one bot");
      const text = (await b.innerText()).replace(/\s+/g, " ").trim();
      assert(["Physics", "Sub", "working Sub", "needs you Sub", "working Physics", "needs you Physics"].includes(text), "block text: " + text);
    }
    assert(await page.locator("#view .card").count() === 0, "home should not list bot cards");
    assert((await page.locator(".unsorted-link").innerText()).includes("not in a project"), "no link to the unsorted bots");
    await page.screenshot({ path: path.join(SHOTS, "home.png"), fullPage: true });
  });

  await check("the lead's mood follows its team", async () => {
    await go("#/");
    // the sub project has a bot open in a terminal and busy
    assert((await page.locator('.block.leadblock[href="#/p/sub"] .say').innerText()).includes("working"), "sub lead should look busy");
    assert(await page.locator('.block.leadblock[href="#/p/physics"] .say').count() === 0, "physics lead should be calm");
  });

  await check("talk to a project's lead on its page", async () => {
    setState({ master_reply: `Newton wrote ten MCQs.\n[[tell ${S_PHYS} | Add answers]]` });
    await go("#/p/physics");
    assert(await page.locator("#hero .lead-me .bot").count() === 1, "lead bot missing in the header");
    assert(!(await page.locator("#lead").isVisible()), "lead chat should wait behind its tab");
    await page.click("#hero .lead-me");
    assert(await page.locator("#lead").isVisible(), "lead chat not visible after clicking the lead");
    await page.fill("#leadAsk", "What did the team do?");
    await page.keyboard.press("Enter");
    await until(async () => (await page.locator("#leadThread").innerText()).includes("Newton wrote ten MCQs."), "no answer from the lead", 10000);
    const c = calls().find(c => c.argv[0] === "-p");
    assert(c.cwd === path.join(home, ".config/blip/leads/physics"), "lead ran in " + c.cwd);
    assert(await page.locator("#leadThread [data-act=tell]").count() === 1, "no Send button in the lead's answer");
    await page.screenshot({ path: path.join(SHOTS, "lead.png"), fullPage: true });
    clearCalls();
    await page.click("#leadThread [data-act=tell]");
    await until(() => calls().some(c => c.argv.join(" ") === `--bg --resume ${S_PHYS} -- Add answers`), "tell action did not send");
  });

  await check("lead chat: new conversation, and none on the Unsorted page", async () => {
    await go("#/p/physics");
    await tab("lead");
    await page.waitForTimeout(1200);
    await page.click("#leadNew");
    await until(() => !(config().leads || {}).physics, "lead conversation not reset");
    await go("#/p/other");
    assert(!(await page.locator("#lead").isVisible()), "Unsorted should have no lead");
  });

  await check("Blip hands a question to a project's lead", async () => {
    setState({ master_reply: "Physics should check this.\n[[ask physics | Is paper 3 finished?]]" });
    await go("#/ask");
    await page.locator("#summon").click().catch(() => {});
    await page.fill("#ask", "Is paper 3 done?");
    await page.keyboard.press("Enter");
    await until(async () => (await page.locator("#thread [data-act=ask]").count()) === 1, "no Ask-the-lead button", 10000);
    await page.screenshot({ path: path.join(SHOTS, "ask-lead.png"), fullPage: true });
    clearCalls();
    await page.click("#thread [data-act=ask]");
    const c = await until(() => calls().find(c => c.argv[0] === "-p"), "lead was not asked");
    assert(c.cwd === path.join(home, ".config/blip/leads/physics") && c.argv.at(-1) === "Is paper 3 finished?", JSON.stringify(c));
    await go("#/p/physics");
    await tab("lead");
    await until(async () => (await page.locator("#leadThread").innerText()).includes("Is paper 3 finished?"), "question not shown on the project page", 10000);
  });

  await check("HTML in a session title is shown as text, never run", async () => {
    for (const h of ["#/", "#/p/other"]) {
      await go(h);
      assert(await page.evaluate(() => window.__xss) === undefined, "the title's onerror ran on " + h);
      assert(await page.locator('img[src="x"]').count() === 0, "an <img> from a title got into the page on " + h);
    }
    // the title is in the bot's hover card: point at that bot, then read it
    const id = await page.evaluate(() => [...document.querySelectorAll(".card")].find(c => c.textContent.includes("Title <img"))?.dataset.id);
    assert(id, "no bot with that title on the page");
    await page.locator(`.card[data-id="${id}"]`).hover(); await page.waitForTimeout(250);
    assert((await page.locator(`.card[data-id="${id}"] .pop`).innerText()).includes('Title <img src=x onerror="window.__xss=1"> & "quotes"'), "title text not shown literally");
  });

  await check("project page lists its bot and the quick task fills the job box", async () => {
    await go("#/p/physics");
    await page.locator(`.card[data-id="${S_PHYS}"]`).waitFor();
    assert((await page.locator(".card").count()) === 1, "physics should show exactly one bot");
    assert(!(await page.locator("[data-quick]").first().isVisible()), "quick tasks should hide until the job box is used");
    await page.click("#task");
    await page.locator("[data-quick]").first().click();
    assert(await page.locator("#task").inputValue() === "Make a paper", "quick task did not fill the box");
    await page.screenshot({ path: path.join(SHOTS, "project.png"), fullPage: true });
  });

  await check("Start bot runs claude --bg in the project folder", async () => {
    await go("#/p/physics");
    await page.fill("#task", "Write a marking scheme");
    await page.fill("#name", "Marker");
    await page.click("#composer button[type=submit]");
    const c = await until(() => calls().find(c => c.argv[0] === "--bg"), "no claude --bg call");
    assert(JSON.stringify(c.argv) === JSON.stringify(["--bg", "-n", "Marker", "--", "Write a marking scheme"]), "argv " + JSON.stringify(c.argv));
    assert(c.cwd === path.join(home, "work/physics"), "cwd " + c.cwd);
    await until(async () => (await page.locator("#task").inputValue()) === "", "job box not cleared after starting");
  });

  await check("an untrusted folder offers a terminal to trust it", async () => {
    await go("#/p/physics");
    setState({ responses: { "--bg": { out: "Error: this folder is not trusted", code: 1 } } }); clearCalls();
    await page.fill("#task", "Plan the week");
    await page.click("#composer button[type=submit]");
    await until(async () => (await toast()).includes("doesn't trust"), "no trust message");
    await page.click("#toast [data-pterm]");
    const c = await until(() => calls().find(c => c.tool === "gnome-terminal"), "no terminal opened");
    assert(c.cwd === path.join(home, "work/physics") || JSON.stringify(c).includes("work/physics"), "terminal not in the project folder");
    setState({ responses: {} });
  });

  await check("connections page: status, sign in, add, who holds the key", async () => {
    setState({ responses: { mcp: { out: "claude.ai Google Calendar: https://c.example/mcp - ✔ Connected\nnotes: https://n.example (HTTP) - ! Needs authentication\nplugin:eng:slack: https://s.example (HTTP) - ! Needs authentication" } } }); clearCalls();
    await go("#/c");
    await until(async () => (await page.locator(".corb").count()) >= 3, "no planets in the sky");
    const notes = page.locator(".corb", { hasText: "notes" });
    assert(await notes.evaluate(el => el.classList.contains("s-signin")), "notes should glow as sign-in needed");
    assert(!(await page.locator(".csky").innerText()).includes("slack"), "a plugin nobody uses should wait below the sky");
    await notes.click();
    assert((await page.locator("#sheetPop").innerText()).includes("sign in once"), "detail should say to sign in");
    await page.click("#sheetPop [data-connsignin]");
    const t = await until(() => calls().find(c => c.tool === "gnome-terminal"), "sign in opened no terminal");
    assert(t.argv.at(-1) === "/mcp", "terminal should open /mcp: " + JSON.stringify(t.argv));
    await page.keyboard.press("Escape");
    await page.click(".corb.add");
    await page.fill("#connAddForm [name=name]", "github");
    await page.fill("#connAddForm [name=target]", "https://api.example.com/mcp");
    await page.click("#connAddForm .btn.primary");
    await until(() => calls().find(c => c.argv[0] === "mcp" && c.argv[1] === "add"), "add didn't run");
    assert(await page.locator("#sheetPop").isHidden(), "add sheet should close");
    await until(async () => !(await page.evaluate(() => connBusy)) && (await page.locator(".corb", { hasText: "Google Calendar" }).count()) === 1, "calendar planet missing");
    await page.locator(".corb", { hasText: "Google Calendar" }).click();
    assert((await page.locator("#sheetPop").innerText()).toLowerCase().includes("who may use it"), "holders missing");
    await page.keyboard.press("Escape");
    setState({ responses: {} });
  });

  await check("Terminal button opens a terminal resuming the bot", async () => {
    await go("#/p/physics");
    await act(page.locator(`.card[data-id="${S_PHYS}"]`), "terminal");
    const c = await until(() => calls().find(c => c.tool === "gnome-terminal"), "no terminal opened");
    assert(c.argv.slice(-2).join(" ") === "--resume " + S_PHYS, "argv " + JSON.stringify(c.argv));
    assert(c.gnome_screen === null, "terminal inherited a stale GNOME_TERMINAL_SCREEN");
    await until(async () => (await toast()).includes("Opened"), "no 'Opened' toast");
  });

  await check("a broken terminal shows an error instead of 'Opened'", async () => {
    fs.writeFileSync(path.join(stateDir, "tool_exit.json"), '{"gnome-terminal": 1}');
    await go("#/p/physics");
    await act(page.locator(`.card[data-id="${S_PHYS}"]`), "terminal");
    await until(async () => (await toast()).includes("simulated failure"), "error toast not shown");
    fs.unlinkSync(path.join(stateDir, "tool_exit.json"));
  });

  await check("chat panel shows the conversation and sends a reply", async () => {
    await go("#/p/physics");
    await act(page.locator(`.card[data-id="${S_PHYS}"]`), "chat");
    await until(async () => (await page.locator("#msgs").innerText()).includes("Here are ten questions."), "transcript not shown");
    await page.fill("#sendText", "Now make it harder");
    await page.click("#send button[type=submit]");
    const c = await until(() => calls().find(c => c.argv[0] === "--bg"), "message not sent");
    assert(c.argv.join(" ") === `--bg --resume ${S_PHYS} -- Now make it harder`, "argv " + c.argv.join(" "));
    await page.screenshot({ path: path.join(SHOTS, "chat.png") });
  });

  await check("renaming a bot in the chat panel saves the name", async () => {
    await page.click("#dName");
    await page.keyboard.type("Newton");
    await page.keyboard.press("Enter");
    await until(() => config().bots[S_PHYS]?.name === "Newton", "name not saved");
    await go("#/p/physics");
    assert((await page.locator("main").innerText()).includes("Newton"), "new name not shown on the card");
  });

  await check("moving a bot to another project", async () => {
    await go("#/p/other");
    await act(page.locator(`.card[data-id="${S_WAIT}"]`), "chat");
    await page.selectOption("#dProject", "sub");
    await until(() => config().sessions[S_WAIT] === "sub", "move not saved");
    await page.keyboard.press("Escape");
    await go("#/p/sub");
    assert(await page.locator(`.card[data-id="${S_WAIT}"]`).count() === 1, "bot not shown in its new project");
  });

  await check("waiting bot: reply stops it and continues the same session", async () => {
    await go("#/p/sub");
    await act(page.locator(`.card[data-id="${S_WAIT}"]`), "chat");
    await page.fill("#sendText", "yes go ahead");
    await page.click("#send button[type=submit]");
    await until(() => calls().some(c => c.argv[0] === "--bg"), "reply not sent", 10000);
    const seq = calls().filter(c => c.tool === "claude").map(c => c.argv.slice(0, 2).join(" "));
    assert(seq[0] === "stop bg-wait" && seq[1] === "--bg --resume", "calls " + JSON.stringify(seq));
    await page.keyboard.press("Escape");
  });

  await check("Stop and Logs on background bots", async () => {
    await go("#/p/other");
    const busy = page.locator('.card[data-id="55555555-5555-4555-8555-555555555555"]');
    await act(busy, "logs");
    await until(async () => (await page.locator("#msgs").innerText()).includes("log line for bg-busy"), "logs not shown");
    await page.keyboard.press("Escape");
    await act(busy, "stop");
    await until(() => calls().some(c => c.argv.join(" ") === "stop bg-busy"), "stop not called");
  });

  await check("filter chips and search on a project page", async () => {
    await go("#/p/other");
    const before = await page.locator(".card").count();
    await page.fill("#search2", "printer");
    await page.waitForTimeout(300);
    const after = await page.locator(".card").count();
    assert(before > 1 && after === 0 || after === 1, `search: ${before} -> ${after} cards`);
    await page.fill("#search2", "");
    await page.locator('[data-f="done"]').click();
    await page.waitForTimeout(200);
    const states = await page.locator(".card").evaluateAll(cs => cs.map(c => c.className));
    assert(states.length >= 1 && states.every(c => c.includes("s-done")), "done filter shows " + JSON.stringify(states));
  });

  await check("edit a project in the dialog", async () => {
    await go("#/p/physics");
    await page.click("[data-editproject=physics]");
    await page.fill("#projForm [name=about]", "Edited from the UI");
    await page.fill("#projForm [name=links]", "Docs | https://example.com\nbroken line");
    await page.click("#projForm button[value=save]");
    await until(() => config().projects[0].about === "Edited from the UI", "edit not saved");
    assert(JSON.stringify(config().projects[0].links) === '[{"label":"Docs","target":"https://example.com","share":false}]', "links " + JSON.stringify(config().projects[0].links));
    await until(async () => (await page.locator("main").innerText()).includes("Edited from the UI"), "new description not shown");
  });

  await check("context tab: share a link, teach every bot, block a path, read the notes; a bot shows what it knows", async () => {
    const phys = path.join(home, "work/physics"), notes = path.join(phys, "CLAUDE.md"), local = path.join(phys, ".claude/settings.local.json");
    const hadNotes = fs.existsSync(notes) ? fs.readFileSync(notes, "utf8") : null;
    try {
      await go("#/p/physics");
      await tab("ctx");
      await page.locator(".headzone .orb").first().waitFor();
      assert(await page.locator(".shelf .orb.shelfitem").count() >= 1, "unshared links should wait on the shelf");
      await page.locator(".shelf .orb").first().hover();
      await page.locator(".shelf .mv").first().click();
      await until(() => config().projects.find(p => p.id === "physics").links[0].share === true, "link not shared");
      await until(async () => (await page.locator(".headzone .orb.link").count()) >= 1, "a shared link should move into the head");
      await page.click("[data-ctxteachopen]");
      await page.fill("[data-ctxteach] input", "Use SI units");
      await page.keyboard.press("Enter");
      await until(() => fs.existsSync(notes) && fs.readFileSync(notes, "utf8").includes("- Use SI units"), "note not added to CLAUDE.md");
      await page.locator('[data-ctxread$="CLAUDE.md"]').first().click();
      await until(async () => (await page.locator(".cx-text").innerText()).includes("Use SI units"), "notes not shown in the reader");
      await page.click("[data-ctxmem]");
      await page.locator("#memPop .mp-card").waitFor();
      await page.keyboard.press("Escape");
      assert(await page.locator("#memPop").isHidden(), "Escape should close the memory pop-up");
      await page.click("[data-raddopen=deny]");
      await page.fill("[data-radd=deny] input", "secrets/");
      await page.keyboard.press("Enter");
      assert((await page.locator(".rreview").innerText()).includes("Read(./secrets/**)"), "no review before saving");
      assert(!fs.existsSync(local), "saved before you pressed Save");
      await page.click("[data-rsave]");
      await until(() => fs.existsSync(local) && JSON.parse(fs.readFileSync(local, "utf8")).permissions.deny.includes("Read(./secrets/**)"), "block not saved");
      await until(async () => (await page.locator(".rreview").count()) === 0, "review bar should go after saving");
      await tab("bots");
      await page.locator(`.card[data-id="${S_PHYS}"]`).click();
      await page.click("#dKnow");
      await until(async () => (await page.locator("#mindPop .mtile").count()) === 2, "the bot's mind did not pop up");
      assert(await page.locator("#mindPop .msky .bot").count() === 1, "the bot should sit in the middle of its mind");
      assert(await page.locator("#mindPop .morb.link").count() >= 1, "shared link not shown around the bot");
      await page.keyboard.press("Escape");
      assert(await page.locator("#mindPop").isHidden() && await page.locator("#drawer").evaluate(d => d.classList.contains("open")), "Esc should close the pop-up, not the chat");
      await page.click("#dClose");
    } finally {
      if (hadNotes === null) fs.rmSync(notes, { force: true }); else fs.writeFileSync(notes, hadNotes);
      fs.rmSync(path.join(phys, ".claude"), { recursive: true, force: true });
      await post("context-share", { project: "physics", target: config().projects.find(p => p.id === "physics").links[0].target, share: false });
    }
  });

  await check("project link and Claude-in-terminal buttons", async () => {
    await go("#/p/physics");
    await tab("ctx");
    await page.locator("[data-open='https://example.com']").first().click();
    await until(() => calls().some(c => c.tool === "browser" && c.argv[0] === "https://example.com"), "link not opened");
    await page.click("[data-pterm=physics]");
    await until(() => calls().some(c => c.tool === "gnome-terminal"), "project terminal not opened");
  });

  await check("first run: welcome page suggests folders, one becomes a project", async () => {
    const cfgFile = path.join(home, ".config/blip/config.json");
    savedConfig = fs.readFileSync(cfgFile, "utf8");
    fs.writeFileSync(cfgFile, JSON.stringify({ projects: [], sessions: {}, bots: {} }));
    await go("#/");
    assert((await page.locator("#intro").innerText()).includes("as a team of bots"), "welcome page not shown");
    await page.screenshot({ path: path.join(SHOTS, "welcome.png"), fullPage: true });
    const sug = page.locator("[data-suggest]").first();
    await sug.waitFor({ timeout: 5000 });
    await sug.click();
    assert(await page.locator("#projForm [name=folder]").inputValue() === "~/misc", "folder not prefilled");
    await page.click("#projForm button[value=save]");
    await until(() => config().projects.some(p => p.folder === "~/misc"), "project not created");
    await until(() => page.url().includes("#/p/misc"), "did not go to the new project: " + page.url());
  });

  await check("remove a project", async () => {
    await go("#/p/misc");
    await page.click("[data-editproject=misc]");
    await page.click("#projDelete");
    await until(() => !config().projects.some(p => p.id === "misc"), "project not removed");
  });

  await check("phone-size welcome page has no sideways scrolling", async () => {
    await page.setViewportSize({ width: 390, height: 844 });
    await go("#/");
    const w = await page.evaluate(() => document.documentElement.scrollWidth);
    const wide = await page.evaluate(() => [...document.querySelectorAll("body *")].filter(e => e.getBoundingClientRect().right > 392)
      .slice(0, 4).map(e => `${e.tagName.toLowerCase()}#${e.id}.${[...e.classList].join(".")} right=${Math.round(e.getBoundingClientRect().right)}`));
    await page.screenshot({ path: path.join(SHOTS, "phone-welcome.png"), fullPage: true });
    await page.setViewportSize({ width: 1360, height: 900 });
    fs.writeFileSync(path.join(home, ".config/blip/config.json"), savedConfig);
    assert(w <= 392, `welcome page is ${w}px wide on a 390px screen: ${wide.join(", ")}`);
  });

  await check("map shows Blip, a lead per project, and their bots; a bot opens its chat", async () => {
    await go("#/map");
    assert(await page.locator(".tnav a.on").innerText() === "Map", "Map tab not highlighted");
    assert(await page.locator(".map .ocore").count() === 1, "no Blip in the middle");
    const leadsShown = await page.locator(".map .olead").count();
    assert(leadsShown >= config().projects.length, `expected a lead for each project, got ${leadsShown}`);
    assert(await page.locator("#composer").isHidden() && await page.locator("#void").isHidden(), "other page parts showing on the map");
    await page.locator(`.map .mbot[data-id="${S_PHYS}"]`).click();
    await until(async () => (await page.locator("#msgs").innerText()).includes("Here are ten questions."), "chat did not open from the map");
    await page.keyboard.press("Escape");
    await page.screenshot({ path: path.join(SHOTS, "map.png"), fullPage: true });
  });

  await check("workflow canvas: drag two bots in, connect them, add context, run until the Tester approves", async () => {
    const S_TWO = "abababab-1111-4111-8111-abababababab", phys = path.join(home, "work/physics");
    const dir = path.join(home, ".claude/projects", phys.replace(/\//g, "-"));
    fs.writeFileSync(path.join(dir, S_TWO + ".jsonl"), [["user", "Test helper"], ["assistant", "Ready."]].map(([role, text]) =>
      JSON.stringify({ type: role, cwd: phys, timestamp: "2026-12-14T10:00:00Z", message: { role, content: role === "user" ? text : [{ type: "text", text }] } })).join("\n") + "\n");
    setState({ simulate_bg: true, bg_replies: ["Wrote add().", "FAIL: add(2, 2) gave 5.", "Fixed it.", "All tests pass.\nAPPROVED"] });
    await go("#/p/physics");
    await tab("flows");
    await page.locator("[data-newflow]").click();
    await until(async () => (await page.evaluate(() => location.hash)).startsWith("#/flow/"), "canvas page did not open");
    await page.locator("#fxCanvas").waitFor();
    await page.fill("#fxName", "Calc");
    await page.fill("#fxGoal", "Make add() in calc.py");
    await page.locator(`[data-fxbot="${S_PHYS}"]`).dragTo(page.locator("#fxCanvas"), { targetPosition: { x: 330, y: 110 } });
    await page.locator(`[data-fxbot="${S_TWO}"]`).dragTo(page.locator("#fxCanvas"), { targetPosition: { x: 560, y: 300 } });
    const ids = await page.$$eval("#fxNodes .fbot", els => els.map(e => e.dataset.node));
    assert(ids.length === 2, "expected 2 bots on the canvas, got " + ids.length);
    const link = async (from, to) => {
      const h = await page.locator(`[data-handle="${from}"]`).boundingBox(), t = await page.locator(`[data-node="${to}"]`).boundingBox();
      await page.mouse.move(h.x + h.width / 2, h.y + h.height / 2); await page.mouse.down();
      await page.mouse.move(t.x + 30, t.y + t.height / 2, { steps: 6 }); await page.mouse.up();
    };
    await link("start", ids[0]); await link(ids[0], ids[1]); await link(ids[1], ids[0]); await link(ids[1], "goal");
    await link(ids[0], ids[0]);   // refused: a bot can't send to itself
    assert(await page.locator("#fxPaths [data-edge]").count() === 4, "expected 4 arrows");
    await page.locator(`[data-edge="${ids[0]}-${ids[1]}"] .hit`).dispatchEvent("pointerdown");
    await page.fill("#fxPanel [data-fx=context]", "Run the tests with pytest.");
    await until(() => (config().workflows[0].edges || []).find(e => e.context === "Run the tests with pytest."), "arrow context not saved");
    const wf = config().workflows[0];
    assert(wf.name === "Calc" && wf.goal === "Make add() in calc.py", "name/goal not saved");
    assert(wf.nodes.filter(n => n.kind === "bot").map(n => n.role).join() === "Coder,Tester", "roles " + wf.nodes.map(n => n.role));
    await page.screenshot({ path: path.join(SHOTS, "workflow-build.png") });
    await page.locator("[data-fxact=run]").click();
    await until(async () => (await page.locator("#fxStatus .pill").innerText()) === "Finished", "workflow did not finish", 15000);
    const sends = calls().filter(c => c.argv[0] === "--bg");
    assert(sends.length === 4, "expected 4 messages, got " + sends.length);
    assert(sends[1].argv[2] === S_TWO && sends[1].argv.at(-1).includes("Run the tests with pytest."), "tester didn't get the arrow's context");
    await page.locator("#fxCanvas").click({ position: { x: 20, y: 600 } });   // empty canvas: the panel shows the history
    await until(async () => (await page.locator(".fx-log").innerText()).includes("FAIL: add(2, 2) gave 5."), "hand-off history missing");
    await page.screenshot({ path: path.join(SHOTS, "workflow-done.png") });
    await go("#/p/physics");
    await tab("flows");
    assert((await page.locator("#flows .flowrow").innerText()).includes("Coder ⇄ Tester"), "project page doesn't list the workflow");
    await page.locator("#flows .flowrow").click();
    await page.locator("[data-fxact=delete]").click();
    await until(() => config().workflows.length === 0, "workflow not deleted");
    // the page goes back to the project after deleting: wait for that, so it can't land in the next check
    await until(async () => (await page.evaluate(() => location.hash)) === "#/p/physics", "did not go back to the project");
    fs.unlinkSync(path.join(dir, S_TWO + ".jsonl"));
    setState({ simulate_bg: false });
  });

  await check("workflow canvas: a template fills the canvas, conditions and ✋ show on arrows, undo works", async () => {
    const id = (await post("flow-new", { project: "physics", name: "From a template" })).output;
    await go("#/flow/" + id);
    assert((await page.locator(".fx-checks").innerText()).includes("Write the end goal"), "checklist should ask for the goal");
    await page.locator('[data-fxtpl="0"]').click();
    const opts = await page.$$eval("#fxPanel [data-tplbot]", s => s.map(x => x.value));
    assert(opts.length === 2 && opts.every(Boolean), "template should preselect a bot for each role: " + opts);
    await page.locator("[data-fxtpl-use]").click();
    await until(() => (config().workflows.find(w => w.id === id).edges || []).length === 4, "template not saved");
    const w = config().workflows.find(w => w.id === id);
    assert(w.nodes.filter(n => n.kind === "bot").map(n => n.role).join() === "Coder,Tester", "roles " + w.nodes.map(n => n.role));
    const back = w.edges.find(e => e.to !== "goal" && e.from !== "start" && w.nodes.find(n => n.id === e.from).role === "Tester");
    await page.locator(`[data-edge="${back.id}"] .hit`).dispatchEvent("pointerdown");
    await page.selectOption("#fxPanel [data-fx=when]", "contains");
    await page.fill("#fxPanel [data-fx=match]", "FAIL");
    await page.check("#fxPanel [data-fx=approve]");
    await until(() => { const e = config().workflows.find(w => w.id === id).edges.find(e => e.id === back.id); return e.when === "contains" && e.match === "FAIL" && e.approve; }, "arrow settings not saved");
    assert((await page.locator(`[data-edge="${back.id}"] text`).first().textContent()) === "if✋", "arrow badge should show the condition and ✋");
    await page.locator("#fxCanvas").click({ position: { x: 20, y: 600 } });
    await page.keyboard.press("Control+z"); await page.keyboard.press("Control+z"); await page.keyboard.press("Control+z");
    await until(() => !config().workflows.find(w => w.id === id).nodes.some(n => n.kind === "bot"), "undo did not go back to the empty canvas");
    await page.locator("[data-fxact=delete]").click();
    await until(async () => (await page.evaluate(() => location.hash)) === "#/p/physics", "did not go back to the project");
  });

  await check("Ask Blip: question, answer, and its action button", async () => {
    await post("master-new", {});
    setState({ master_reply: `The printer bot needs you.\n[[tell ${S_WAIT} | Yes, go ahead]]\n[[start physics | Check paper 3]]` });
    await go("#/ask");
    await page.locator("#summon").click().catch(() => {});
    await page.fill("#ask", "Who needs me?");
    await page.keyboard.press("Enter");
    await until(async () => (await page.locator("#thread").innerText()).includes("The printer bot needs you."), "no answer", 10000);
    assert(await page.locator("[data-act=tell]").count() === 1, "no Send button for the tell line");
    assert(await page.locator("[data-act=start]").count() === 1, "no Start button for the start line");
    await page.screenshot({ path: path.join(SHOTS, "ask.png"), fullPage: true });
    await page.click("[data-act=start]");
    const c = await until(() => calls().find(c => c.argv[0] === "--bg"), "start action did nothing");
    assert(c.argv.join(" ") === "--bg -- Check paper 3" && c.cwd === path.join(home, "work/physics"), JSON.stringify(c));
    await until(async () => (await page.locator("[data-act=start]").textContent()).includes("Started"), "button not marked done");
  });

  await check("Ask Blip: new conversation", async () => {
    await page.waitForTimeout(1500);
    await page.click("#masterNew");
    await until(() => !config().master, "master conversation not reset");
  });

  await check("delete a bot: asks first, then its chat is gone", async () => {
    const S_DEL = "dededede-1111-4111-8111-dededededede", phys = path.join(home, "work/physics");
    const file = path.join(home, ".claude/projects", phys.replace(/\//g, "-"), S_DEL + ".jsonl");
    fs.writeFileSync(file, JSON.stringify({ type: "user", cwd: phys, timestamp: "2026-12-14T10:00:00Z", message: { role: "user", content: "Throwaway job" } }) + "\n");
    // it is in a workflow: while that runs, the bar only offers to open the workflow
    const fid = (await post("flow-new", { project: "physics", name: "Throwaway flow" })).output;
    await post("flow-save", { id: fid, nodes: [{ id: "a", kind: "bot", sid: S_DEL, role: "Helper", x: 100, y: 100 }], edges: [{ from: "start", to: "a" }] });
    // a running workflow waiting on the bot's 99th reply, so the engine leaves it running
    const setStatus = st => { const f = path.join(home, ".config/blip/config.json"), c = config(), w = c.workflows.find(w => w.id === fid);
      Object.assign(w, { status: st, active: st === "running" ? { a: { turns: 99, since: 0 } } : {} }); fs.writeFileSync(f, JSON.stringify(c)); };
    setStatus("paused"); setStatus("running");
    await go("#/p/physics");
    await page.locator(`.card[data-id="${S_DEL}"]`).click();
    await page.click("#dDel");
    assert((await page.locator("#dConfirm").innerText()).includes("Pause or stop that workflow first"), "running workflow not explained");
    assert(!(await page.locator("#dDelYes").isVisible()) && await page.locator("#dDelFlow").isVisible(), "should offer to open the workflow, not delete");
    await page.click("#dDelNo");
    setStatus("paused");
    await go("#/p/physics");
    await page.locator(`.card[data-id="${S_DEL}"]`).click();
    await page.click("#dDel");
    const bar = await page.locator("#dConfirm").innerText();
    assert(bar.includes("can't be undone") && bar.includes("Throwaway flow") && bar.includes("taken out"), "no warning before deleting: " + bar);
    await page.click("#dDelNo");
    assert(!(await page.locator("#dConfirm").isVisible()) && fs.existsSync(file), "cancel should keep the bot");
    await page.click("#dDel");
    await page.click("#dDelYes");
    await until(() => !fs.existsSync(file), "chat file not deleted");
    await until(async () => (await page.locator(`.card[data-id="${S_DEL}"]`).count()) === 0, "bot still on the page");
    assert(!(await page.locator("#drawer").evaluate(d => d.classList.contains("open"))), "drawer should close");
    assert(config().workflows.find(w => w.id === fid).nodes.every(n => n.sid !== S_DEL), "bot still in the workflow");
    await post("flow-delete", { id: fid });
  });

  await check("live: switch on, see what bots do, answer asks from the tray and the chat", async () => {
    const S_BUSY = "55555555-5555-4555-8555-555555555555", S_SUB = "22222222-2222-4222-8222-222222222222";
    const hook = (ev, sid, extra = {}) => fetch(URL + "api/hook", { method: "POST", headers: { "X-Blip": "1" },
      body: JSON.stringify({ hook_event_name: ev, session_id: sid, cwd: home, ...extra }) }).then(r => r.json());
    setState({ agents: [{ sessionId: S_SUB, kind: "interactive", status: "busy", pid: 4242, cwd: home },
                        { sessionId: S_BUSY, id: "bg-busy", kind: "background", status: "busy", cwd: home }] });
    await go("#/p/other");
    await page.click("#liveChip");
    await page.click("[data-liveset='1']");
    await until(async () => (await page.locator("#liveChip").getAttribute("class")).includes("on"), "Live not on");
    const settings = JSON.parse(fs.readFileSync(path.join(home, ".claude/settings.json"), "utf8"));
    assert(settings.hooks.PermissionRequest, "no hook in settings.json");
    await page.keyboard.press("Escape");
    // a working bot says what it's doing, and the page updates without waiting for the next poll
    await hook("PreToolUse", S_BUSY, { tool_name: "Edit", tool_input: { file_path: home + "/main.py" } });
    await until(async () => (await page.locator(`.card[data-id="${S_BUSY}"] .cnow`).textContent().catch(() => "")) === "editing main.py", "activity line not shown", 2500);
    // a background bot's ask waits for the answer from the tray
    const held = hook("PermissionRequest", S_BUSY, { tool_name: "Bash", tool_input: { command: "make deploy" } });
    await until(() => page.locator("#asks .askc").count(), "ask not in the tray");
    assert((await page.locator("#asks").innerText()).includes("make deploy"), "the tray doesn't show the command");
    assert((await page.title()).startsWith("(1)"), "tab title has no count");
    await page.locator("#asks [data-askans=allow]").click();
    const res = await held;
    assert(res.output.hookSpecificOutput.decision.behavior === "allow", "hook got " + JSON.stringify(res));
    await until(async () => (await page.locator("#asks .askc").count()) === 0, "ask still in the tray");
    // a reply in the chat answers an ask with "no, do this instead"
    const held2 = hook("PermissionRequest", S_BUSY, { tool_name: "Write", tool_input: { file_path: home + "/a.txt", content: "hello" } });
    await until(() => page.locator("#asks .askc").count(), "second ask not shown");
    await page.locator("#asks [data-askopen]").first().click();
    await until(() => page.locator("#dAsk:not([hidden])").count(), "drawer has no ask");
    assert((await page.locator("#dAsk").innerText()).includes("hello"), "the drawer doesn't show what it will write");
    await page.fill("#sendText", "Write b.txt instead");
    await page.click("#send button[type=submit]");
    const res2 = await held2;
    assert(res2.output.hookSpecificOutput.decision.message === "Write b.txt instead", "hook got " + JSON.stringify(res2));
    await page.keyboard.press("Escape");
    // a terminal bot's ask points to its terminal
    await hook("PermissionRequest", S_SUB, { tool_name: "Bash", tool_input: { command: "ls" } });
    await until(() => page.locator("#asks [data-askterm]").count(), "terminal ask not shown");
    for (const sid of [S_BUSY, S_SUB]) await hook("SessionEnd", sid);
    await page.click("#liveChip");
    await page.click("[data-liveset='0']");
    await until(async () => !(await page.locator("#liveChip").getAttribute("class")).includes(" on"), "Live still on");
    assert(!JSON.parse(fs.readFileSync(path.join(home, ".claude/settings.json"), "utf8")).hooks, "hooks left in settings.json");
    await page.keyboard.press("Escape");
  });

  await check("new bot with a mode and model; try another way starts a copy", async () => {
    await go("#/p/other");
    await page.click("#task");
    await page.selectOption("#newMode", "manual");
    await page.selectOption("#newModel", "haiku");
    await page.fill("#task", "Check the logs");
    await page.click("#composer .primary");
    await until(() => calls().some(c => c.argv[0] === "--bg"), "bot not started");
    const argv = calls().find(c => c.argv[0] === "--bg").argv;
    assert(argv.join(" ").includes("--permission-mode manual --model haiku"), "argv " + argv.join(" "));
    await page.reload(); await page.waitForTimeout(600);
    assert(await page.locator("#newMode").inputValue() === "manual", "mode not remembered");
    await page.evaluate(() => { for (const k of ["newMode", "newModel"]) localStorage.removeItem("blip:" + k); });
    clearCalls();
    await page.evaluate(id => openDrawer(id), S_WAIT); await page.waitForTimeout(500);
    await page.click("#dFork");
    assert(await page.locator("#send button[type=submit]").textContent() === "Start copy", "no Start copy button");
    await page.fill("#sendText", "Try the other printer");
    await page.click("#send button[type=submit]");
    await until(() => calls().some(c => c.argv.includes("--fork-session")), "fork not started");
    await page.locator("#dQuick [data-quick]").first().click();
    assert(await page.inputValue("#sendText") === "Yes, go ahead.", "quick reply didn't fill the box");
    await page.fill("#sendText", "");
    assert(!(await page.locator("#send").getAttribute("class") || "").includes("forking"), "still in fork mode");
    await page.keyboard.press("Escape");
  });

  await check("universal bot: make one, start a copy in a project, see where it came from", async () => {
    await go("#/u");
    assert(await page.locator(".tnav a.on").innerText() === "Universal", "Universal tab not highlighted");
    await page.click("[data-uninew]");
    await page.fill("#uniForm [name=name]", "Reviewer");
    await page.fill("#uniForm [name=role]", "Reviews code for bugs");
    await page.fill("#uniForm [name=instructions]", "Look for bugs first.");
    await page.fill("#uniForm [name=task]", "Review the latest changes");
    await page.selectOption("#uniForm [name=model]", "sonnet");
    await page.click("#uniForm button[value=save]");
    await until(() => (config().universal || []).some(t => t.id === "reviewer"), "universal bot not saved");
    await until(() => page.locator(".udetail").count(), "its details did not open");
    clearCalls(); setState({ next_bg: S_PHYS.slice(0, 8) });
    await page.locator("[data-uniuse=physics]").click();
    await until(async () => (await page.inputValue("#task")) === "Review the latest changes", "first job not filled in");
    assert(await page.locator("#newModel").inputValue() === "sonnet", "model not taken from the universal bot");
    await page.fill("#task", "Review the latest changes. We use pytest.");
    await page.click("#composer .primary");
    await until(() => calls().some(c => c.argv[0] === "--bg"), "copy not started");
    const argv = calls(true).find(c => c.argv[0] === "--bg").argv;
    assert(argv.includes("Reviewer") && argv[argv.indexOf("--append-system-prompt") + 1].includes("Look for bugs first."), "argv " + argv.join(" "));
    await until(() => page.locator(`.card[data-id="${S_PHYS}"] .cfrom`).count(), "the card doesn't say it came from Reviewer");
    setState({ next_bg: null });
    await page.evaluate(() => post("universal-delete", { id: "reviewer" })); await page.waitForTimeout(300);
  });

  await check("keys: give a bot Chrome and the calendar (ask first); its next message carries them", async () => {
    const cj = path.join(home, ".claude.json");
    fs.writeFileSync(cj, JSON.stringify({ claudeAiMcpEverConnected: ["claude.ai Google Calendar"] }));
    await go("#/p/physics"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_PHYS); await page.waitForTimeout(500);
    await page.click("#dKeys");
    await page.locator("[data-kset=chrome][data-kl=on]").click();
    await page.locator("[data-kset='mcp:claude_ai_Google_Calendar'][data-kl=ask]").click();
    await until(() => { const k = (config().botKeys || {})[S_PHYS] || {}; return k.chrome === "on" && k["mcp:claude_ai_Google_Calendar"] === "ask"; }, "keys not saved");
    await page.keyboard.press("Escape");
    assert(!(await page.locator("#keyPop").isVisible()), "Esc didn't close the keys");
    assert(await page.locator("#drawer.open").count(), "Esc closed the chat too");
    await until(async () => (await page.locator("#dKeys").innerText()).includes("2"), "key count not on the button");
    clearCalls();
    await page.fill("#sendText", "Book a slot for the lab");
    await page.click("#send button[type=submit]");
    const c = await until(() => calls(true).find(c => c.argv.includes("--resume")), "message not sent");
    assert(c.argv.includes("--chrome") && c.argv[c.argv.indexOf("--settings") + 1].includes("mcp__claude_ai_Google_Calendar"), "argv " + c.argv.join(" "));
    await page.evaluate(id => post("keys-save", { scope: "bot", id, keys: { chrome: "", "mcp:claude_ai_Google_Calendar": "" } }), S_PHYS);
    fs.unlinkSync(cj);
    await page.keyboard.press("Escape");
  });

  await check("keys: a bot asks for a key in its reply; one click gives it for an hour and tells the bot", async () => {
    const cj = path.join(home, ".claude.json"), phys = path.join(home, "work/physics");
    fs.writeFileSync(cj, JSON.stringify({ claudeAiMcpEverConnected: ["claude.ai Google Calendar"] }));
    const tr = fs.readdirSync(path.join(home, ".claude/projects")).map(d => path.join(home, ".claude/projects", d, S_PHYS + ".jsonl")).find(f => fs.existsSync(f));
    fs.appendFileSync(tr, JSON.stringify({ type: "assistant", cwd: phys, timestamp: new Date().toISOString(), message: { role: "assistant",
      content: [{ type: "text", text: "I can't see your calendar.\n[[key Google Calendar | to find a free lab slot]]" }] } }) + "\n");
    await go("#/p/physics"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_PHYS);
    await until(() => page.locator(".keyask [data-keygive]").count(), "no Give button for the key it asked for");
    assert((await page.locator(".keyask").innerText()).includes("to find a free lab slot"), "the reason is missing");
    clearCalls();
    await page.locator(".keyask [data-for='3600']").click();
    await until(() => ((config().keyUntil || {})[S_PHYS] || {})["mcp:claude_ai_Google_Calendar"] > Date.now() + 3500e3, "not given for an hour");
    const c = await until(() => calls(true).find(c => c.argv.includes("--resume")), "the bot was not told");
    assert(c.argv.at(-1).startsWith("You have the Google Calendar key now"), "argv " + c.argv.join(" "));
    assert(c.argv[c.argv.indexOf("--allowedTools") + 1].includes("mcp__claude_ai_Google_Calendar"), "the key didn't reach the bot");
    await until(async () => (await page.locator(".keyask").innerText()).includes("has it"), "the card doesn't say it has the key now");
    await page.click("#dKeys");
    await until(async () => (await page.locator("#keyPop").innerText()).includes("h left"), "time left not shown");
    await page.locator("[data-kdur='3600']").click();
    assert(await page.locator("[data-kdur='3600'].on").count(), "duration not chosen");
    await page.keyboard.press("Escape");
    await page.evaluate(id => post("keys-save", { scope: "bot", id, keys: { "mcp:claude_ai_Google_Calendar": "" } }), S_PHYS);
    fs.unlinkSync(cj);
    await page.keyboard.press("Escape");
  });

  await check("a bot's question with options shows as buttons; one click answers it", async () => {
    const phys = path.join(home, "work/physics");
    const tr = fs.readdirSync(path.join(home, ".claude/projects")).map(d => path.join(home, ".claude/projects", d, S_PHYS + ".jsonl")).find(f => fs.existsSync(f));
    fs.appendFileSync(tr, JSON.stringify({ type: "assistant", cwd: phys, timestamp: new Date().toISOString(), message: { role: "assistant",
      content: [{ type: "tool_use", id: "toolu_q1", name: "AskUserQuestion", input: { questions: [{ question: "Which paper first?", header: "Paper",
        multiSelect: false, options: [{ label: "Paper 1", description: "The MCQs" }, { label: "Paper 2" }] }] } }] } }) + "\n");
    await go("#/p/physics"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_PHYS);
    await until(() => page.locator(".qask [data-qask]").count(), "no option buttons");
    assert((await page.locator(".qask").innerText()).includes("Which paper first?"), "question missing");
    clearCalls();
    await page.locator(".qask [data-o='1']").click();
    const c = await until(() => calls(true).find(c => c.argv.includes("--resume")), "the answer was not sent");
    assert(c.argv.at(-1) === "My answer: Paper 2", "argv " + c.argv.join(" "));
    await page.keyboard.press("Escape");
  });

  await check("what fills the memory window opens in a larger pop-up; Esc closes only that", async () => {
    const phys = path.join(home, "work/physics");
    const tr = fs.readdirSync(path.join(home, ".claude/projects")).map(d => path.join(home, ".claude/projects", d, S_PHYS + ".jsonl")).find(f => fs.existsSync(f));
    const call = (id, total, tool) => JSON.stringify({ type: "assistant", cwd: phys, timestamp: new Date().toISOString(), message: { id, role: "assistant", model: "claude-haiku-5-5",
      content: tool ? [{ type: "tool_use", id: "t" + id, name: tool, input: { file_path: phys + "/big.pdf" } }] : [{ type: "text", text: "Read it." }],
      usage: { input_tokens: 0, cache_read_input_tokens: total } } }) + "\n";
    fs.appendFileSync(tr, call("m1", 30000, "Read") + call("m2", 52000));
    await go("#/p/physics"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_PHYS);
    await until(() => page.locator("#dRail [data-fillopen]").count(), "no 'What fills it' in the rail");
    await page.click("#dRail [data-fillopen]");
    await until(() => page.locator("#sheetPop .fbar").isVisible(), "the pop-up didn't open");
    const txt = await page.locator("#sheetPop").innerText();
    assert(txt.includes("Read big.pdf") && txt.includes("When it started"), "breakdown missing: " + txt.slice(0, 200));
    await page.keyboard.press("Escape");
    assert(await page.locator("#sheetPop").isHidden(), "Esc didn't close the pop-up");
    assert(await page.locator("#drawer.open").count(), "Esc closed the chat too");
    await page.keyboard.press("Escape");
  });

  await check("a plan shows readable with Approve; approving takes the bot out of plan mode", async () => {
    const phys = path.join(home, "work/physics");
    const tr = fs.readdirSync(path.join(home, ".claude/projects")).map(d => path.join(home, ".claude/projects", d, S_PHYS + ".jsonl")).find(f => fs.existsSync(f));
    fs.appendFileSync(tr, JSON.stringify({ type: "assistant", cwd: phys, timestamp: new Date().toISOString(), message: { role: "assistant",
      content: [{ type: "tool_use", id: "toolu_p1", name: "ExitPlanMode", input: { plan: "# Mark paper 2\n\n## Steps\n- Read the answers\n- See [the guide](https://example.com/guide)" } }] } }) + "\n");
    await go("#/p/physics"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_PHYS);
    await until(() => page.locator(".qask.plan [data-planok]").count(), "no Approve button");
    assert(await page.locator(".qask.plan .mh", { hasText: "Steps" }).count(), "heading not shown as a heading");
    assert(await page.locator('.qask.plan a[href="https://example.com/guide"]').count(), "link not clickable");
    assert(!(await page.locator(".qask.plan").innerText()).includes("##"), "raw markdown shown");
    clearCalls();
    await page.locator(".qask.plan [data-mode=manual]").click();
    const c = await until(() => calls(true).find(c => c.argv.includes("--resume")), "approval not sent");
    assert(c.argv.at(-1) === "Your plan is approved. Go ahead.", "argv " + c.argv.join(" "));
    assert(c.argv[c.argv.indexOf("--permission-mode") + 1] === "manual", "mode not changed: " + c.argv.join(" "));
    await page.keyboard.press("Escape");
  });

  await check("a working background bot can be stopped from its chat", async () => {
    const S_BUSY = "55555555-5555-4555-8555-555555555555";
    await go("#/"); await page.waitForTimeout(300);
    await page.evaluate(id => openDrawer(id), S_BUSY);
    await until(() => page.locator("#sendStop").isVisible(), "no Stop button while it works");
    clearCalls();
    await page.click("#sendStop");
    await until(() => calls().find(c => c.argv[0] === "stop"), "stop not sent");
    await page.keyboard.press("Escape");
  });

  await check("a bot's mind: see what it changed in a file and put the file back", async () => {
    const phys = path.join(home, "work/physics"), target = path.join(phys, "notes.md");
    fs.writeFileSync(target, "line one\nline TWO\n");
    const hist = path.join(home, ".claude/file-history", S_PHYS); fs.mkdirSync(hist, { recursive: true });
    fs.writeFileSync(path.join(hist, "bb22@v1"), "line one\nline two\n");
    const tr = fs.readdirSync(path.join(home, ".claude/projects")).map(d => path.join(home, ".claude/projects", d, S_PHYS + ".jsonl")).find(f => fs.existsSync(f));
    fs.appendFileSync(tr, JSON.stringify({ type: "file-history-snapshot", snapshot: { trackedFileBackups: { "notes.md": { backupFileName: "bb22@v1", version: 1, backupTime: "2026-12-14T10:00:00Z" } } } }) + "\n"
      + JSON.stringify({ type: "assistant", cwd: phys, message: { role: "assistant", content: [{ type: "tool_use", name: "Edit", input: { file_path: target } }] } }) + "\n");
    await go("#/p/physics");
    await page.evaluate(id => openDrawer(id), S_PHYS); await page.waitForTimeout(500);
    await page.click("#dKnow");
    await page.locator("[data-mindtab=changed]").click();
    await page.locator("[data-change]").first().click();
    await until(() => page.locator(".diff .dl.add").count(), "no diff shown");
    assert((await page.locator(".diff").innerText()).includes("line TWO"), "diff doesn't show the new line");
    await page.screenshot({ path: path.join(SHOTS, "change.png") });
    await page.click("[data-undoask]");
    await page.click("[data-undoyes]");
    await until(() => fs.readFileSync(target, "utf8") === "line one\nline two\n", "file not put back");
    await page.keyboard.press("Escape");  // back to the mind
    assert(await page.locator(".msky").count(), "Esc should go back to the mind first");
    await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
    fs.unlinkSync(target);
  });

  await check("phone-size screen has no sideways scrolling", async () => {
    await page.setViewportSize({ width: 390, height: 844 });
    for (const h of ["#/", "#/p/physics", "#/p/other"]) {
      await go(h);
      const w = await page.evaluate(() => document.documentElement.scrollWidth);
      assert(w <= 392, `${h} is ${w}px wide on a 390px screen`);
    }
    await page.screenshot({ path: path.join(SHOTS, "phone.png"), fullPage: true });
    await page.setViewportSize({ width: 1360, height: 900 });
  });

  await check("no errors in the browser console", async () => {
    assert(errors.length === 0, errors.join("\n"));
  });
} finally {
  await browser.close();
  world.kill();
}
const failed = results.filter(r => r[0] === "FAIL");
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed. Screenshots in ${SHOTS}`);
process.exit(failed.length ? 1 : 0);
