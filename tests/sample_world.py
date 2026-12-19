"""Sample data for the README screenshots: made-up projects, bots, lead chats and a Blip conversation.
Built on the fake world in world.py, so nothing real is read, changed or opened.

    python3 tests/sample_world.py [port]     runs it on http://localhost:8798 (default) until Ctrl+C
    node tests/shots.mjs                     takes the screenshots in docs/
"""
import json
import re
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from world import World


def sid(n):
    return f"{n:08x}-aaaa-4aaa-8aaa-{n:012x}"


def stamp(minutes_ago):
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


PROJECTS = [
    {"id": "novel", "name": "Novel draft", "icon": "✍️", "color": "#8b5cf6", "folder": "~/work/novel",
     "about": "Chapters, character notes, editing passes", "tasks": ["Proofread the latest chapter"]},
    {"id": "shop", "name": "Shop website", "icon": "🛍️", "color": "#f97316", "folder": "~/work/shop",
     "about": "Online store: product pages, checkout, SEO", "tasks": ["Run the test suite"],
     "links": [{"label": "Live shop", "target": "https://shop.example.com", "share": True},
               {"label": "Design mockups", "target": "~/work/shop/design/mockups.pdf", "share": True},
               {"label": "Product photos", "target": "~/work/shop/photos"},
               {"label": "Price list", "target": "~/work/shop/prices.xlsx"},
               {"label": "Payment docs", "target": "https://docs.example.com/payments"}]},
    {"id": "sales", "name": "Sales analysis", "icon": "📊", "color": "#06b6d4", "folder": "~/work/sales",
     "about": "Monthly reports, charts, forecasts"},
    {"id": "habit", "name": "Habit app", "icon": "📱", "color": "#22c55e", "folder": "~/work/habit",
     "about": "Mobile app for daily habits"},
]

# (session number, project, title, minutes ago, [(role, text), ...], agent entry or None)
BOTS = [
    (1, "novel", "Chapter 7 rewrite", 1, [
        ("user", "Rewrite chapter 7 so the letter scene comes last."),
        ("assistant", "I moved the letter scene to the end of the chapter and smoothed the two transitions it touched. Reading it through once more now.")],
     {"kind": "background", "status": "busy"}),
    (2, "novel", "Character timeline", 95, [
        ("user", "Make a timeline of where every character is in chapters 1-6."),
        ("assistant", "Done: timeline.md lists each character by chapter. Two clashes: Mara is in two cities in chapter 4.")],
     {"kind": "background", "status": "idle", "state": "done"}),
    (3, "novel", "Title ideas", 60 * 26, [
        ("user", "Give me 20 title ideas."), ("assistant", "Here are twenty, grouped by mood.")], None),
    (4, "shop", "Product page speed", 0, [
        ("user", "The product pages are slow on phones. Find out why and fix it."),
        ("assistant", "Working on it: images are now lazy-loaded and resized. Page weight went from 4.1 MB to 900 KB.")],
     {"kind": "background", "status": "busy"}),
    (5, "shop", "Checkout bug", 3, [
        ("user", "Customers say the discount code disappears at checkout."),
        ("assistant", "Found it: the code is applied before shipping is added, then shipping resets the total. Shall I fix it and add a test?")],
     {"kind": "background", "status": "idle", "state": "waiting"}),
    (6, "shop", "SEO titles", 60 * 5, [
        ("user", "Write better page titles for the 12 category pages."),
        ("assistant", "Updated all 12 titles and descriptions.")], None),
    (7, "sales", "November report", 22, [
        ("user", "Make the November sales report with charts."),
        ("assistant", "report-nov.pdf is ready: sales up 8%, returns down. Charts are in charts/.")],
     {"kind": "background", "status": "idle", "state": "done"}),
    (8, "sales", "Forecast Q1", 60 * 30, [
        ("user", "Forecast Q1 from the last two years."), ("assistant", "Forecast saved to forecast-q1.xlsx.")], None),
    (11, "shop", "Discount codes · Coder", 6, [
        ("user", "You are the Coder in \"Discount codes\"..."),
        ("assistant", "Added discount codes to the cart: code field, validation and the total. Tester: please test codes with shipping and expired codes."),
        ("user", "[Discount codes · round 2] From the Tester: 2 of 9 tests fail: expired codes are accepted."),
        ("assistant", "Fixed: expired codes are refused with a clear message. Tester: please run the tests again.")],
     {"kind": "background", "status": "idle", "state": "done"}),
    (12, "shop", "Discount codes · Tester", 0, [
        ("user", "You are the Tester in \"Discount codes\"..."),
        ("assistant", "Wrote 9 tests in tests/test_discount.py. 2 fail: expired codes are accepted (test_expired, test_expired_with_shipping)."),
        ("user", "[Discount codes · round 2] From the Coder: Fixed: expired codes are refused...")],
     {"kind": "background", "status": "busy"}),
    (9, "habit", "Streak reminders", 12, [
        ("user", "Add a reminder when a streak is about to break."),
        ("assistant", "Added an evening reminder that only fires if today's habit is not done yet.")],
     {"kind": "interactive", "status": "idle"}),
    (10, "habit", "Dark mode", 60 * 9, [
        ("user", "Add dark mode."), ("assistant", "Dark mode follows the phone's setting now.")], None),
]

LEAD_CHATS = {
    "shop": [
        ("user", "What's going on in the shop today?"),
        ("assistant", "Two bots are busy here. **Product page speed** is almost done: pages went from 4.1 MB to 900 KB. "
                      "**Checkout bug** found the cause and is waiting for your OK to fix it.\n\n"
                      "[[tell " + sid(5) + " | Yes, fix it and add a test for discount + shipping.]]"),
    ],
}

MASTER_CHAT = [
    ("user", "What needs me right now?"),
    ("assistant", "One thing: **Checkout bug** in Shop website is waiting for your OK to fix the discount code.\n\n"
                  "Everything else is fine: Chapter 7 rewrite and Product page speed are working, and the November report is done.\n\n"
                  "[[tell " + sid(5) + " | Yes, go ahead and fix it, with a test.]]\n"
                  "[[ask novel | Are there other continuity clashes like Mara in chapter 4?]]"),
]


class SampleWorld(World):
    def reset(self):
        import shutil
        shutil.rmtree(self.home / ".claude", ignore_errors=True)
        agents = []
        for n, pid, title, ago, chat, agent in BOTS:
            cwd = str(self.home / "work" / pid)
            lines = [{"type": role, "cwd": cwd, "timestamp": stamp(ago + (len(chat) - i)),
                      "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]}}
                     for i, (role, text) in enumerate(chat)]
            lines.append({"type": "ai-title", "aiTitle": title})
            # earlier work, for the activity strip: tool-only replies (not shown in the chat) over the last two weeks
            work = [{"type": "assistant", "cwd": cwd, "timestamp": stamp(60 * 24 * d + 30 * k), "message": {
                        "role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "tool_use", "name": "Read", "input": {}}],
                        "usage": {"input_tokens": 4, "cache_read_input_tokens": 30000 + 9000 * n, "output_tokens": 600 + 40 * k}}}
                    for d in range(1, 14) if (d * 7 + n * 3) % 5 for k in range((d * n + 3) % 9)]
            self.write_session(sid(n), cwd, work + lines)
            t = time.time() - ago * 60
            os.utime(self.session_path(sid(n), cwd), (t, t))
            if agent:
                a = {"sessionId": sid(n), "cwd": cwd, **agent}
                if a["kind"] == "background":
                    a["id"] = f"bg-{n}"
                else:
                    a["pid"] = 4000 + n
                agents.append(a)
        cfg = {"projects": [dict(p) for p in PROJECTS], "sessions": {}, "bots": {}, "leads": {},
               "universal": [  # made-up universal bots; two sample bots are copies of the Reviewer
                   {"id": "reviewer", "name": "Reviewer", "role": "Reviews changes for bugs before I merge", "model": "sonnet", "mode": "plan",
                    "instructions": "Look for bugs first, then readability.\nList problems by file, most serious first.\nNever change files yourself.",
                    "task": "Review the latest changes", "created": 0},
                   {"id": "writer", "name": "Writer", "role": "Writes clear docs and READMEs", "model": "", "mode": "acceptEdits",
                    "instructions": "Short sentences. Show an example before explaining it.", "task": "", "created": 0},
                   {"id": "tester", "name": "Tester", "role": "Writes and runs tests until they pass", "model": "haiku", "mode": "auto",
                    "instructions": "Write the smallest test that shows the problem, then fix the code until every test passes.", "task": "", "created": 0}],
               "made": {sid(5)[:8]: "reviewer", sid(1)[:8]: "reviewer", sid(7)[:8]: "tester"},
               # keys: one bot may use Chrome and asks before using the calendar; the Shop never gets Gmail
               "botKeys": {sid(1): {"chrome": "on", "mcp:claude_ai_Google_Calendar": "ask"}}}
        cfg["universal"][0]["keys"] = {"mcp:github": "on"}
        next(p for p in cfg["projects"] if p["id"] == "shop")["keys"] = {"mcp:claude_ai_Gmail": "off", "chrome": "ask"}
        # made-up connections, names only (Blip never reads their secrets)
        (self.home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"github": {"command": "github-mcp"}, "notion": {"command": "notion-mcp"}},
            "claudeAiMcpEverConnected": ["claude.ai Gmail", "claude.ai Google Calendar", "claude.ai Google Drive"]}))
        for p in PROJECTS:
            (self.home / p["folder"][2:]).mkdir(parents=True, exist_ok=True)
            (self.home / p["folder"][2:] / "CLAUDE.md").write_text(f"# {p['name']}\n")
        shop = self.home / "work" / "shop"
        (shop / "CLAUDE.md").write_text("# Shop website\n\nNext.js store. Run `npm test` before you say a change is done.\n\n"
                                        "## Notes from Blip\n- Prices are in EUR, always with VAT\n- Never touch the payment keys in .env\n")
        mem = self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(shop)) / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        (mem / "MEMORY.md").write_text("- [Checkout flow](checkout.md) — discount runs before shipping\n- [Test data](test-data.md) — fixtures live in tests/fixtures\n")
        (mem / "checkout.md").write_text("---\nname: checkout\ndescription: The discount is applied before shipping is added\n---\nShipping resets the total, so discounts must be re-applied.\n")
        (mem / "test-data.md").write_text("---\nname: test-data\ndescription: Product fixtures live in tests/fixtures/products.json\n---\n")
        (shop / ".claude").mkdir(exist_ok=True)
        (shop / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {
            "additionalDirectories": [str(self.home / "work" / "shared-assets")], "deny": ["Read(./.env)"], "allow": ["Bash(npm test:*)"]}}))
        (self.home / "work" / "shared-assets").mkdir(parents=True, exist_ok=True)
        for i, (key, chat) in enumerate([*LEAD_CHATS.items(), ("master", MASTER_CHAT)]):
            s = sid(100 + i)
            cwd = str(self.blip_home / "master" if key == "master" else self.blip_home / "leads" / key)
            self.write_session(s, cwd, [{"type": role, "cwd": cwd, "timestamp": stamp(5 - j),
                                         "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]}}
                                        for j, (role, text) in enumerate(chat)])
            if key == "master":
                cfg["master"] = {"sessionId": s}
            else:
                cfg["leads"][key] = {"sessionId": s}
        now = int(time.time() * 1000)
        cfg["workflows"] = [{
            "id": "discount", "name": "Discount codes", "project": "shop", "status": "running", "note": "", "handoffs": 3, "maxHandoffs": 8,
            "goal": "Customers can enter a discount code at checkout. Expired codes are refused, and the tests pass.",
            "approve": False, "created": now - 40 * 60000, "ask": None, "introduced": ["c", "t"], "queue": [],
            "active": {"t": {"turns": 1, "since": now - 60000}},
            "nodes": [{"id": "start", "kind": "start", "x": 30, "y": 230},
                      {"id": "c", "kind": "bot", "sid": sid(11), "role": "Coder", "brief": "Write the code and fix what the Tester reports.", "x": 210, "y": 110},
                      {"id": "t", "kind": "bot", "sid": sid(12), "role": "Tester", "brief": "Write and run tests. Report failures with the output.", "x": 480, "y": 250},
                      {"id": "goal", "kind": "goal", "x": 720, "y": 120}],
            "edges": [{"id": "start-c", "from": "start", "to": "c", "context": "Start with the code field in checkout.html.", "passReply": True},
                      {"id": "c-t", "from": "c", "to": "t", "context": "Run pytest -q and report only failures.", "passReply": True},
                      {"id": "t-c", "from": "t", "to": "c", "context": "", "passReply": True, "when": "contains", "match": "fail"},
                      {"id": "t-goal", "from": "t", "to": "goal", "context": "", "passReply": True}],
            "log": [{"t": now - 40 * 60000, "from": None, "to": "Coder", "text": "Customers can enter a discount code at checkout.", "edges": ["start-c"]},
                    {"t": now - 25 * 60000, "from": "Coder", "to": "Tester", "text": "Added discount codes to the cart: code field, validation and the total.", "edges": ["c-t"]},
                    {"t": now - 12 * 60000, "from": "Tester", "to": "Coder", "text": "2 of 9 tests fail: expired codes are accepted.", "edges": ["t-c"]},
                    {"t": now - 1 * 60000, "from": "Coder", "to": "Tester", "text": "Fixed: expired codes are refused with a clear message.", "edges": ["c-t"]}]},
            {"id": "draft", "name": "Release notes", "project": "shop", "status": "draft", "note": "", "handoffs": 0, "maxHandoffs": 8,
             "goal": "", "approve": False, "created": now - 5 * 60000, "ask": None, "introduced": [], "queue": [], "active": {}, "log": [],
             "nodes": [{"id": "start", "kind": "start", "x": 30, "y": 220}, {"id": "goal", "kind": "goal", "x": 540, "y": 220}], "edges": []}]
        (self.state / "state.json").unlink(missing_ok=True)
        self.set_state(agents=agents, master_reply="")
        self.set_config(cfg)
        self.clear_calls()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    w = SampleWorld(int(sys.argv[1]) if len(sys.argv) > 1 else 8798).start()
    print(f"Sample Blip on http://localhost:{w.port}  (fake home {w.home})  Ctrl+C to stop", flush=True)
    try:
        w.proc.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        w.stop()
