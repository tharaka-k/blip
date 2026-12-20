"""Tests for server.py, against a fake home and a fake `claude` (see world.py).

Run:  python3 -m unittest discover -s tests -v
"""
import http.client
import json
import re
import shutil
import socket
import threading
import time
import unittest
from pathlib import Path

from world import S_BUSY, S_MASTER, S_NIGHT, S_PHYS, S_SUB, S_WAIT, S_XSS, World

W = None


def setUpModule():
    global W
    W = World().start()


def tearDownModule():
    W.stop()


KEY_FLAGS = {"--disallowedTools", "--allowedTools", "--settings", "--append-system-prompt"}


def nokeys(argv):
    """A command line without the flags that hand out keys (Chrome, web lookups, connections) and the extra instructions."""
    out, skip, rest = [], False, False
    for a in argv:
        if skip:
            skip = False
        elif rest or a not in KEY_FLAGS | {"--chrome", "--no-chrome"}:
            out.append(a)
            rest = rest or a == "--"
        else:
            skip = a in KEY_FLAGS
    return out


class Base(unittest.TestCase):
    def setUp(self):
        W.reset()

    def ok(self, action, body=None, **kw):
        code, res = W.post(action, body, **kw)
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"], res)
        return res["output"]

    def fails(self, action, body=None, contains="", **kw):
        code, res = W.post(action, body, **kw)
        self.assertEqual(code, 400, res)
        self.assertFalse(res["ok"])
        self.assertIn(contains.lower(), res["error"].lower())
        return res["error"]


# ---------------------------------------------------------------- security
class Security(Base):
    def test_page_is_served(self):
        code, body = W.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"<html", body.lower())

    def test_foreign_host_header_is_refused(self):
        # DNS rebinding: a site that points its own name at 127.0.0.1.
        self.assertEqual(W.get("/api/bots", headers={"Host": "evil.example:8799"})[0], 403)
        self.assertEqual(W.post("project-save", {"name": "x"}, headers={"Host": "evil.example"})[0], 403)

    def test_post_needs_x_blip_header(self):
        code, _ = W.request("POST", "/api/project-save", raw=b'{"name":"x"}',
                            headers={"Content-Type": "text/plain", "X-Blip": "0"})
        self.assertEqual(code, 403)
        self.assertEqual(len(W.config()["projects"]), 2)

    def test_listens_on_localhost_only(self):
        ips = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1", "127.0.1.1"}
        for ip in ips:
            with self.assertRaises(OSError):
                socket.create_connection((ip, W.port), timeout=0.5).close()

    def test_unknown_get_and_action(self):
        self.assertEqual(W.get("/api/nothing")[0], 404)
        self.fails("explode", {}, "unknown action")

    def test_bad_json_is_a_clean_error(self):
        code, res = W.request("POST", "/api/assign", raw=b"{not json")
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])


# ---------------------------------------------------------------- reading sessions
class Bots(Base):
    def test_titles_states_and_projects(self):
        bots = W.bots()
        p = bots[S_PHYS]
        self.assertEqual(p["title"], "Physics paper")          # custom title beats the AI title
        self.assertEqual(p["state"], "sleeping")
        self.assertEqual(p["project"], "physics")
        self.assertEqual(p["turns"], 1)                        # noise and sidechain lines don't count
        self.assertEqual(p["lastPrompt"], "Write ten MCQs about waves\nwith traps")
        self.assertEqual(p["lastReply"], "Second part of the answer.")
        self.assertEqual(bots[S_SUB]["state"], "working")
        self.assertEqual(bots[S_SUB]["project"], "sub")         # the deepest matching project wins
        self.assertEqual(bots[S_SUB]["title"], "Sub project bot")
        self.assertEqual(bots[S_WAIT]["state"], "needs-you")
        self.assertEqual(bots[S_WAIT]["title"], "Fix the printer")  # first line of the first prompt
        self.assertEqual(bots[S_WAIT]["project"], "other")
        self.assertEqual(bots[S_NIGHT]["state"], "done")           # live only, no transcript yet
        self.assertEqual(bots[S_NIGHT]["title"], "Night job")
        self.assertEqual(bots[S_BUSY]["state"], "working")

    def test_master_sessions_are_hidden(self):
        self.assertNotIn(S_MASTER, W.bots())

    def test_sorted_newest_first(self):
        updated = [b["updated"] for b in W.get("/api/bots")[1]["bots"]]
        self.assertEqual(updated, sorted(updated, reverse=True))

    def test_projects_in_response(self):
        _, j = W.get("/api/bots")
        ids = [p["id"] for p in j["projects"]]
        self.assertEqual(ids, ["physics", "sub"])
        self.assertEqual(j["projects"][0]["path"], str(W.physics))

    def test_new_lines_are_picked_up(self):
        W.bots()
        path = W.session_path(S_PHYS, W.physics)
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "cwd": str(W.physics), "message": {"content": "Another question"}}) + "\n")
            f.write('{"type": "assistant", "message": {"content": [{"type": "text", "text": "half')  # unfinished line
        b = W.bots()[S_PHYS]
        self.assertEqual((b["turns"], b["lastPrompt"]), (2, "Another question"))
        with open(path, "a") as f:
            f.write(' done"}]}}\n')
        self.assertEqual(W.bots()[S_PHYS]["lastReply"], "half done")

    def test_rewritten_file_is_read_again(self):
        W.bots()
        W.write_session(S_PHYS, W.physics, [{"type": "user", "cwd": str(W.physics), "message": {"content": "Fresh"}}])
        b = W.bots()[S_PHYS]
        self.assertEqual((b["title"], b["turns"]), ("Fresh", 1))

    def test_file_rewritten_in_place_with_more_text(self):
        W.bots()
        path = W.session_path(S_WAIT, W.misc)
        with open(path, "w") as f:  # same file (same inode), new and longer content
            for i in range(5):
                f.write(json.dumps({"type": "user", "cwd": str(W.misc), "message": {"content": f"Rewritten question {i}"}}) + "\n")
        b = W.bots()[S_WAIT]
        self.assertEqual((b["title"], b["turns"]), ("Rewritten question 0", 5))

    def test_broken_lines_are_skipped(self):
        path = W.session_path(S_PHYS, W.physics)
        with open(path, "a") as f:
            f.write("this is not json\n\n")
        self.assertEqual(W.get("/api/bots")[0], 200)

    def test_claude_agents_failing_still_lists_saved_sessions(self):
        W.set_state(responses={"agents": {"out": "boom", "code": 1}})
        bots = W.bots()
        self.assertIn(S_PHYS, bots)
        self.assertEqual(bots[S_WAIT]["state"], "sleeping")

    def test_transcript(self):
        _, j = W.get(f"/api/transcript?id={S_PHYS}")
        self.assertEqual([m["role"] for m in j["messages"]], ["user", "assistant"])
        self.assertEqual(j["messages"][1]["text"], "Here are ten questions.\n\nSecond part of the answer.")
        self.assertGreater(j["version"], 0)

    def test_transcript_rejects_odd_ids(self):
        for bad in ("../../etc/passwd", "*", "", "zzzzzzzz"):
            _, j = W.get("/api/transcript?id=" + bad)
            self.assertEqual(j["messages"], [], bad)

    def test_suggestions(self):
        _, j = W.get("/api/suggest")
        self.assertEqual([s["path"] for s in j["suggestions"]], [str(W.misc)])
        self.assertEqual(j["suggestions"][0]["folder"], "~/misc")


# ---------------------------------------------------------------- settings
class Projects(Base):
    def test_create_edit_delete(self):
        pid = self.ok("project-save", {"name": "My Trading!", "folder": "~/trade", "color": "#112233",
                                       "links": [{"label": "Site", "target": "https://example.com"}, {"label": "", "target": "x"}],
                                       "tasks": ["  a  ", "", "b"]})
        self.assertEqual(pid, "my-trading")
        self.assertTrue((W.home / "trade").is_dir())
        p = next(p for p in W.config()["projects"] if p["id"] == pid)
        self.assertEqual(p["folder"], "~/trade")
        self.assertEqual(p["links"], [{"label": "Site", "target": "https://example.com", "share": False}])
        self.assertEqual(p["tasks"], ["a", "b"])
        self.assertEqual(self.ok("project-save", {"id": pid, "name": "Renamed", "folder": "~/trade"}), pid)
        self.assertEqual(next(p for p in W.config()["projects"] if p["id"] == pid)["name"], "Renamed")
        self.ok("assign", {"sessionId": S_WAIT, "project": pid})
        self.ok("project-delete", {"id": pid})
        self.assertNotIn(pid, [p["id"] for p in W.config()["projects"]])
        self.assertNotIn(S_WAIT, W.config()["sessions"])
        self.assertTrue((W.home / "trade").is_dir())  # files are untouched

    def test_slugs_are_unique_and_never_other(self):
        self.assertEqual(self.ok("project-save", {"name": "Physics"}), "physics-2")
        self.assertEqual(self.ok("project-save", {"name": "Other"}), "other-2")
        self.assertEqual(self.ok("project-save", {"name": "!!!"}), "project")

    def test_validation(self):
        self.fails("project-save", {"name": "  "}, "name")
        self.fails("project-save", {"name": "x", "color": "red"}, "colour")
        self.fails("project-save", {"name": "x", "color": "#12345"}, "colour")
        self.fails("project-save", {"name": "x", "uploadFolder": "../outside"}, "upload folder")
        self.ok("project-save", {"name": "x", "uploadFolder": "/tmp"})  # becomes tmp inside the project
        self.assertEqual(W.config()["projects"][-1]["uploadFolder"], "tmp")
        W.reset()
        self.assertEqual(len(W.config()["projects"]), 2)

    def test_assign_and_unassign(self):
        self.ok("assign", {"sessionId": S_WAIT, "project": "physics"})
        self.assertEqual(W.bots()[S_WAIT]["project"], "physics")
        self.ok("assign", {"sessionId": S_PHYS, "project": "other"})
        self.assertEqual(W.bots()[S_PHYS]["project"], "other")
        self.fails("assign", {"sessionId": S_WAIT, "project": "nope"}, "unknown project")

    def test_bot_names(self):
        self.ok("bot-name", {"sessionId": S_PHYS, "name": "  Newton  "})
        self.assertEqual(W.bots()[S_PHYS]["botName"], "Newton")
        self.ok("bot-name", {"sessionId": S_PHYS, "name": ""})
        self.assertIsNone(W.bots()[S_PHYS]["botName"])

    def test_broken_settings_file_does_not_crash(self):
        (W.blip_home / "config.json").write_text("{oops")
        self.assertEqual(W.get("/api/bots")[0], 200)

    def test_parallel_saves_lose_nothing(self):
        # The page can send several changes at once (e.g. renaming while moving a bot).
        sids = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(30)]
        errors = []

        def rename(sid):
            code, res = W.post("bot-name", {"sessionId": sid, "name": "n" + sid[:4]})
            if code != 200:
                errors.append(res)
        threads = [threading.Thread(target=rename, args=(s,)) for s in sids]
        [t.start() for t in threads]
        [t.join() for t in threads]
        saved = W.config()["bots"]
        self.assertEqual(errors, [])
        self.assertEqual(sorted(saved), sorted(sids), f"{len(sids) - len(saved)} of {len(sids)} renames were lost")


# ---------------------------------------------------------------- actions on bots
class BotActions(Base):
    def test_new_bot(self):
        self.ok("new", {"cwd": "~/misc", "task": "Do it", "name": "Helper"})
        [c] = W.actions()
        self.assertEqual(nokeys(c["argv"]), ["--bg", "-n", "Helper", "--", "Do it"])
        self.assertEqual(c["cwd"], str(W.misc))

    def test_new_bot_task_starting_with_dash_is_not_an_option(self):
        self.ok("new", {"cwd": "~/misc", "task": "--dangerously-skip-permissions"})
        self.assertEqual(nokeys(W.actions()[0]["argv"]), ["--bg", "--", "--dangerously-skip-permissions"])

    def test_new_bot_validation(self):
        self.fails("new", {"cwd": "~/misc", "task": " "}, "task")
        self.fails("new", {"cwd": "~/does-not-exist", "task": "x"}, "does not exist")

    def test_message_sleeping_bot_resumes_it(self):
        self.ok("message", {"sessionId": S_PHYS, "text": "Next one"})
        [c] = W.actions()
        self.assertEqual(nokeys(c["argv"]), ["--bg", "--resume", S_PHYS, "--", "Next one"])
        self.assertEqual(c["cwd"], str(W.physics))

    def test_message_finished_background_bot_stops_it_first(self):
        # A finished background session stays alive (idle); resuming it as it is would start a copy.
        self.ok("message", {"sessionId": S_NIGHT, "text": "One more"})
        self.assertEqual([nokeys(c["argv"]) for c in W.actions()], [["stop", "bg-night"], ["--bg", "--resume", S_NIGHT, "--", "One more"]])

    def test_background_bot_keeps_its_options_until_its_keys_change(self):
        # The real CLI saves a background bot's options and reuses them; other options would start a copy.
        job = W.home / ".claude" / "jobs" / "bg-night"
        job.mkdir(parents=True, exist_ok=True)
        agents = json.loads((W.state / "state.json").read_text())["agents"]
        self.ok("message", {"sessionId": S_NIGHT, "text": "x"})  # what Blip passes today
        flags = W.actions()[-1]["argv"][3:-2]
        (job / "state.json").write_text(json.dumps({"name": "Night job", "respawnFlags": ["--permission-mode", "plan", *flags]}))
        W.set_state(agents=agents); W.clear_calls()
        self.ok("message", {"sessionId": S_NIGHT, "text": "Same keys"})
        self.assertEqual(W.actions()[-1]["argv"], ["--bg", "--resume", S_NIGHT, "--", "Same keys"])
        W.set_state(agents=agents); W.clear_calls()
        self.ok("keys-save", {"scope": "bot", "id": S_NIGHT, "keys": {"chrome": "on"}})
        self.ok("message", {"sessionId": S_NIGHT, "text": "With Chrome"})
        calls = [c["argv"] for c in W.actions()]
        self.assertEqual(calls[0], ["stop", "bg-night"])
        self.assertEqual(calls[1], ["rm", "bg-night"])
        argv = calls[2]
        self.assertEqual(argv[:5], ["--bg", "--resume", S_NIGHT, "--permission-mode", "plan"])
        self.assertIn("--chrome", argv)
        self.assertEqual(argv[argv.index("-n") + 1], "Night job")
        self.ok("keys-save", {"scope": "bot", "id": S_NIGHT, "keys": {"chrome": ""}})
        shutil.rmtree(job)

    def test_approving_a_plan_moves_the_bot_out_of_plan_mode(self):
        job = W.home / ".claude" / "jobs" / "bg-night"
        job.mkdir(parents=True, exist_ok=True)
        agents = json.loads((W.state / "state.json").read_text())["agents"]
        self.ok("message", {"sessionId": S_NIGHT, "text": "x"})
        flags = W.actions()[-1]["argv"][3:-2]
        (job / "state.json").write_text(json.dumps({"name": "Night job", "respawnFlags": ["--permission-mode", "plan", "-n", "Night job", *flags]}))
        W.set_state(agents=agents); W.clear_calls()
        self.fails("message", {"sessionId": S_NIGHT, "text": "Go", "mode": "bypassPermissions"}, "Unknown permission mode")
        self.ok("message", {"sessionId": S_NIGHT, "text": "Your plan is approved. Go ahead.", "mode": "manual"})
        calls = [c["argv"] for c in W.actions()]
        self.assertEqual(calls[1], ["rm", "bg-night"])
        argv = calls[2]
        self.assertNotIn("plan", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")
        self.assertEqual(argv.count("-n"), 1)  # its name once, not twice
        shutil.rmtree(job)

    def test_message_waiting_bot_stops_then_resumes(self):
        self.ok("message", {"sessionId": S_WAIT, "text": "yes"})
        self.assertEqual([nokeys(c["argv"]) for c in W.actions()], [["stop", "bg-wait"], ["--bg", "--resume", S_WAIT, "--", "yes"]])

    def test_message_paused_bot_without_a_process_goes_on(self):
        # A bot paused on "needs you" has no process; the CLI can't confirm stopping it, which is fine.
        W.set_state(responses={"stop": {"out": "couldn't confirm bg-wait was stopped", "code": 1}},
                    agents=[{"sessionId": S_WAIT, "id": "bg-wait", "kind": "background", "status": "waiting", "state": "blocked", "cwd": str(W.misc)}])
        self.ok("message", {"sessionId": S_WAIT, "text": "go on"})
        self.assertEqual([nokeys(c["argv"]) for c in W.actions()], [["stop", "bg-wait"], ["--bg", "--resume", S_WAIT, "--", "go on"]])

    def test_message_waiting_bot_that_wont_stop_is_not_resumed(self):
        W.set_state(responses={"stop": {"out": "ok"}})  # says ok but stays in the list
        W.set_state(agents=[{"sessionId": S_WAIT, "id": "bg-wait", "kind": "background", "status": "busy", "cwd": str(W.misc)}])
        # It is busy now, so the server refuses straight away instead of resuming a running bot.
        self.fails("message", {"sessionId": S_WAIT, "text": "yes"}, "still working")
        self.assertEqual(W.actions(), [])

    def test_message_refusals(self):
        self.fails("message", {"sessionId": S_PHYS, "text": "  "}, "empty")
        self.fails("message", {"sessionId": S_SUB, "text": "hi"}, "open in a terminal")
        self.fails("message", {"sessionId": S_BUSY, "text": "hi"}, "still working")
        self.fails("message", {"sessionId": "deadbeef-0000", "text": "hi"}, "not found")
        self.assertEqual(W.actions(), [])

    def test_message_untrusted_folder_explains(self):
        W.set_state(responses={"--bg": {"out": "Error: this folder is not trusted", "code": 1}})
        self.fails("message", {"sessionId": S_PHYS, "text": "hi"}, "doesn't trust the folder")

    def test_message_copy_is_reported(self):
        W.set_state(responses={"--bg": {"out": "Session is in use; started a copy as abc"}})
        self.fails("message", {"sessionId": S_PHYS, "text": "hi"}, "copy")

    def test_double_send_is_blocked(self):
        W.set_state(responses={"--bg": {"out": "started", "delay": 1.5}})
        results = []
        threads = [threading.Thread(target=lambda: results.append(W.post("message", {"sessionId": S_PHYS, "text": "hi"})[0]))
                   for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), [200, 400])
        self.assertEqual(len([c for c in W.actions() if c["argv"][0] == "--bg"]), 1)

    def test_stop_and_logs_background_only(self):
        self.assertEqual(self.ok("stop", {"sessionId": S_BUSY}), "Stopped bg-busy")
        self.assertEqual(self.ok("logs", {"sessionId": S_WAIT}), "log line for bg-wait")
        self.fails("stop", {"sessionId": S_PHYS}, "only background")
        self.fails("stop", {"sessionId": S_SUB}, "only background")
        self.fails("logs", {"sessionId": S_PHYS}, "only")


# ---------------------------------------------------------------- terminals, links, files
class Desktop(Base):
    def terminal_call(self):
        [c] = W.calls("gnome-terminal")
        return c

    def test_terminal_resumes_sleeping_bot(self):
        self.ok("terminal", {"sessionId": S_PHYS})
        c = self.terminal_call()
        self.assertEqual(c["argv"][0], f"--working-directory={W.physics}")
        self.assertIn(str(Path(W.env()["BLIP_CLAUDE"])), c["argv"])
        self.assertIn("--no-chrome", c["argv"])  # opened in a terminal, it gets the same keys as anywhere else
        self.assertEqual(c["argv"][-2:], ["--resume", S_PHYS])

    def test_terminal_ignores_a_closed_parent_terminal(self):
        # The bug from 2026-12-14: GNOME_TERMINAL_SCREEN of a closed tab made every window fail.
        self.ok("terminal", {"sessionId": S_PHYS})
        self.assertIsNone(self.terminal_call()["gnome_screen"])

    def test_terminal_attaches_background_bot(self):
        self.ok("terminal", {"sessionId": S_WAIT})
        self.assertEqual(self.terminal_call()["argv"][-2:], ["attach", "bg-wait"])

    def fake_proc(self, pid, env):
        d = W.root / "proc" / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
        self.addCleanup(lambda: (d / "environ").unlink())

    def test_terminal_refuses_bot_already_in_a_terminal(self):
        self.fails("terminal", {"sessionId": S_SUB}, "already open")
        self.assertEqual(W.calls("gnome-terminal"), [])
        self.assertEqual(W.calls("gdbus"), [])

    def test_terminal_switches_to_the_open_tab(self):
        tab = "da42dc92-18d1-45bf-8a72-97473a35f814"
        self.fake_proc(4242, {"HOME": "/x", "GNOME_TERMINAL_SCREEN": "/org/gnome/Terminal/screen/" + tab.replace("-", "_")})
        self.assertIn("Switched", self.ok("terminal", {"sessionId": S_SUB}))
        [c] = W.calls("gdbus")
        self.assertIn("org.gnome.Shell.SearchProvider2.ActivateResult", c["argv"])
        self.assertIn(tab, c["argv"])
        self.assertEqual(W.calls("gnome-terminal"), [])

    def test_terminal_not_in_gnome_terminal_explains(self):
        self.fake_proc(4242, {"HOME": "/x", "TERM": "xterm"})
        self.fails("terminal", {"sessionId": S_SUB}, "can't bring that window")
        self.assertEqual(W.calls("gdbus"), [])

    def test_terminal_failure_is_reported(self):
        W.set_tool_exit(gnome_terminal=1)
        self.fails("terminal", {"sessionId": S_PHYS}, "simulated failure")

    def test_project_terminal(self):
        self.ok("project-terminal", {"id": "physics"})
        c = self.terminal_call()
        self.assertEqual(c["argv"][0], f"--working-directory={W.physics}")
        self.assertTrue(c["argv"][-1].endswith("fake_claude.py"))
        self.fails("project-terminal", {"id": "nope"}, "unknown project")

    def test_open_web_link(self):
        self.ok("open", {"target": "https://example.com/a?b=1"})
        time.sleep(0.5)
        self.assertEqual(W.calls("browser")[0]["argv"], ["https://example.com/a?b=1"])

    def test_open_file_inside_project(self):
        (W.physics / "notes.txt").write_text("hi")
        self.ok("open", {"target": "~/work/physics/notes.txt"})
        time.sleep(0.5)
        self.assertEqual(W.calls("xdg-open")[0]["argv"], [str(W.physics / "notes.txt")])

    def test_open_refuses_outside_paths(self):
        (W.home / "secret.txt").write_text("x")
        self.fails("open", {"target": "~/secret.txt"}, "inside a project")
        self.fails("open", {"target": "~/work/physics/../../secret.txt"}, "inside a project")
        self.fails("open", {"target": "/etc/passwd"}, "inside a project")
        self.fails("open", {"target": "file:///etc/passwd"}, "inside a project")
        self.fails("open", {"target": "javascript:alert(1)"}, "inside a project")
        (W.physics / "escape").symlink_to(W.home / "secret.txt")
        self.fails("open", {"target": "~/work/physics/escape"}, "inside a project")
        self.fails("open", {"target": "~/work/physics/missing.txt"}, "not found")
        time.sleep(0.3)
        self.assertEqual(W.calls("xdg-open") + W.calls("browser"), [])


class Uploads(Base):
    def upload(self, name, data, project="physics"):
        return W.request("POST", "/api/upload", raw=data,
                         headers={"X-Project": project, "X-Filename": name, "Content-Type": "application/octet-stream"})

    def test_upload_and_never_overwrite(self):
        for _ in range(3):
            code, res = self.upload("paper%201.pdf", b"PDF")
            self.assertEqual(code, 200, res)
        names = sorted(p.name for p in (W.physics / "inbox").iterdir())
        self.assertEqual(names, ["paper 1-2.pdf", "paper 1-3.pdf", "paper 1.pdf"])

    def test_upload_names_cannot_escape(self):
        for name in ("../../evil.txt", "..%2F..%2Fevil2.txt", "/etc/evil3", "..", ".bashrc", "a\\..\\..\\b.txt"):
            code, res = self.upload(name, b"x")
            self.assertEqual(code, 200, res)
            target = (W.physics / res["output"]["path"]).resolve()
            self.assertIn(W.physics / "inbox", target.parents, name)
        self.assertFalse((W.home / "work" / "evil.txt").exists())

    def test_upload_errors(self):
        self.assertEqual(self.upload("a.txt", b"x", project="nope")[0], 400)
        self.assertEqual(self.upload("a.txt", b"")[0], 400)

    def test_interrupted_upload_leaves_nothing(self):
        s = socket.create_connection(("127.0.0.1", W.port))
        s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: localhost\r\nX-Blip: 1\r\nX-Project: physics\r\n"
                  b"X-Filename: big.bin\r\nContent-Length: 1000\r\n\r\nonly a bit")
        s.shutdown(socket.SHUT_WR)
        reply = b""
        while chunk := s.recv(4096):  # read until the server closes the connection
            reply += chunk
        s.close()
        self.assertIn(b"interrupted", reply)
        self.assertEqual(list((W.physics / "inbox").glob("big*")), [])


# ---------------------------------------------------------------- the master bot
class Master(Base):
    def wait_idle(self):
        for _ in range(100):
            m = W.get("/api/master")[1]
            if not m["busy"]:
                return m
            time.sleep(0.1)
        self.fail("master stayed busy")

    def test_ask_and_continue(self):
        W.set_state(master_reply="Two bots need you.\n[[tell %s | yes]]" % S_WAIT)
        sid = self.ok("ask", {"text": "What needs me?"})
        m = self.wait_idle()
        self.assertIsNone(m["error"])
        self.assertEqual(m["sessionId"], sid)
        self.assertEqual([x["role"] for x in m["messages"]], ["user", "assistant"])
        [call] = [c for c in W.actions() if c["argv"][0] == "-p"]
        argv = call["argv"]
        self.assertEqual(call["cwd"], str(W.blip_home / "master"))
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")  # read-only
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--session-id", argv)
        self.assertEqual(argv[-2:], ["--", "What needs me?"])
        snapshot = (W.blip_home / "master" / "bots.md").read_text()
        self.assertIn(S_WAIT, snapshot)
        self.assertIn("needs-you", snapshot)
        self.assertNotIn(sid, W.bots())  # the master's own session is not a bot

        W.clear_calls()
        self.assertEqual(self.ok("ask", {"text": "And now?"}), sid)
        self.wait_idle()
        argv = [c for c in W.actions() if c["argv"][0] == "-p"][0]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)

    def test_one_question_at_a_time(self):
        W.set_state(master_delay=1.5)
        self.ok("ask", {"text": "first"})
        self.fails("ask", {"text": "second"}, "still thinking")
        self.fails("master-new", {}, "wait")
        self.wait_idle()

    def test_empty_question(self):
        self.fails("ask", {"text": "  "}, "type a question")

    def test_new_conversation(self):
        sid = self.ok("ask", {"text": "hi"})
        self.wait_idle()
        self.ok("master-new", {})
        self.assertIsNone(W.get("/api/master")[1]["sessionId"])
        self.assertNotEqual(self.ok("ask", {"text": "hi again"}), sid)
        self.wait_idle()

    def test_master_failure_is_shown(self):
        W.set_state(responses={"-p": {"out": "Error: rate limited", "code": 1}})
        self.ok("ask", {"text": "hi"})
        self.assertIn("rate limited", self.wait_idle()["error"])


# ---------------------------------------------------------------- project lead bots
class Leads(Base):
    def wait_idle(self, project):
        for _ in range(100):
            m = W.get("/api/master?project=" + project)[1]
            if not m["busy"]:
                return m
            time.sleep(0.1)
        self.fail(project + " lead stayed busy")

    def test_every_project_has_a_lead(self):
        leads = W.get("/api/bots")[1]["leads"]
        self.assertEqual(sorted(leads), ["physics", "sub"])
        self.assertTrue(leads["physics"]["name"])
        self.assertFalse(leads["physics"]["busy"])

    def test_lead_sees_only_its_project(self):
        W.set_state(master_reply="Newton is idle.")
        sid = self.ok("ask", {"project": "physics", "text": "What is my team doing?"})
        m = self.wait_idle("physics")
        self.assertIsNone(m["error"])
        self.assertEqual([x["text"] for x in m["messages"]], ["What is my team doing?", "Newton is idle."])
        [call] = [c for c in W.actions() if c["argv"][0] == "-p"]
        argv = call["argv"]
        self.assertEqual(call["cwd"], str(W.blip_home / "leads" / "physics"))
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
        dirs = argv[argv.index("--add-dir") + 1:argv.index("--")]
        self.assertEqual(dirs, [str(W.home / ".claude" / "projects"), str(W.physics)])
        prompt = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn('lead bot of the project "Physics"', prompt)
        self.assertIn("[[start physics |", prompt)
        snapshot = (W.blip_home / "leads" / "physics" / "bots.md").read_text()
        self.assertIn(S_PHYS, snapshot)
        self.assertNotIn(S_WAIT, snapshot)   # another project's bot
        self.assertNotIn(S_SUB, snapshot)
        self.assertNotIn(sid, W.bots())      # the lead's own session is not a bot
        self.assertEqual(W.config()["leads"]["physics"]["sessionId"], sid)

    def test_lead_continues_its_conversation(self):
        sid = self.ok("ask", {"project": "physics", "text": "one"})
        self.wait_idle("physics")
        W.clear_calls()
        self.assertEqual(self.ok("ask", {"project": "physics", "text": "two"}), sid)
        self.wait_idle("physics")
        argv = [c for c in W.actions() if c["argv"][0] == "-p"][0]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)

    def test_leads_and_blip_think_at_the_same_time(self):
        W.set_state(master_delay=1.0)
        self.ok("ask", {"project": "physics", "text": "a"})
        self.ok("ask", {"project": "sub", "text": "b"})
        self.ok("ask", {"text": "c"})
        self.fails("ask", {"project": "physics", "text": "again"}, "still thinking")
        self.assertTrue(W.get("/api/bots")[1]["leads"]["physics"]["busy"])
        self.wait_idle("physics"); self.wait_idle("sub"); self.wait_idle("master")

    def test_blip_knows_the_leads(self):
        W.set_state(master_reply="Paper 3 is done.")
        self.ok("ask", {"project": "physics", "text": "status?"})
        self.wait_idle("physics")
        self.ok("ask", {"text": "overview"})
        self.wait_idle("master")
        snapshot = (W.blip_home / "master" / "bots.md").read_text()
        self.assertIn("Lead bot: ", snapshot)
        self.assertIn("last said: Paper 3 is done.", snapshot)
        argv = [c for c in W.actions() if c["argv"][0] == "-p"][-1]["argv"]
        self.assertIn("[[ask PROJECT_ID |", argv[argv.index("--append-system-prompt") + 1])

    def test_unknown_project_lead(self):
        self.fails("ask", {"project": "nope", "text": "hi"}, "unknown project")
        self.assertEqual(W.get("/api/master?project=nope")[0], 404)
        self.assertEqual(W.get("/api/master?project=../../etc")[0], 404)

    def test_new_conversation_and_project_removal(self):
        self.ok("ask", {"project": "physics", "text": "hi"})
        self.wait_idle("physics")
        self.ok("master-new", {"project": "physics"})
        self.assertNotIn("physics", W.config().get("leads", {}))
        self.assertIsNone(W.get("/api/master?project=physics")[1]["sessionId"])
        self.ok("ask", {"project": "sub", "text": "hi"})
        self.wait_idle("sub")
        self.ok("project-delete", {"id": "sub"})
        self.assertNotIn("sub", W.config().get("leads", {}))


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- workflows
A_SID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
B_SID = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
C_SID = "cccccccc-3333-4333-8333-cccccccccccc"


def bot(nid, sid, role, brief=""):
    return {"id": nid, "kind": "bot", "sid": sid, "role": role, "brief": brief, "x": 300, "y": 200}


def arrow(f, t, context="", passReply=True):
    return {"id": f"{f}-{t}", "from": f, "to": t, "context": context, "passReply": passReply}


class Workflows(Base):
    def setUp(self):
        super().setUp()
        p = str(W.physics)
        for sid, title in ((A_SID, "Coder bot"), (B_SID, "Tester bot"), (C_SID, "Docs bot")):
            W.write_session(sid, p, [{"type": "user", "cwd": p, "timestamp": "2026-12-14T10:00:00Z",
                                      "message": {"role": "user", "content": title}},
                                     {"type": "assistant", "cwd": p, "timestamp": "2026-12-14T10:00:01Z",
                                      "message": {"role": "assistant", "content": [{"type": "text", "text": "Hi."}]}}])

    def flow(self, fid):
        return next(w for w in W.get("/api/bots")[1]["flows"] if w["id"] == fid)

    def wait(self, fid, pred, what):
        for _ in range(150):
            w = self.flow(fid)
            if pred(w):
                return w
            time.sleep(0.1)
        self.fail(f"workflow never got {what}: {w['status']} {w.get('note')}")

    def make(self, nodes, edges, **kw):
        fid = self.ok("flow-new", {"project": "physics", "name": "Calc"})
        self.ok("flow-save", {"id": fid, "goal": "Make add() in calc.py", "nodes": nodes, "edges": edges, **kw})
        return fid

    def coder_tester(self, **kw):
        return self.make([bot("c", A_SID, "Coder", "Write the code."), bot("t", B_SID, "Tester", "Test it.")],
                         [arrow("start", "c", "Use calc.py."), arrow("c", "t", "Run pytest."), arrow("t", "c"), arrow("t", "goal")], **kw)

    def sends(self):
        return [c for c in W.actions() if c["argv"][:2] == ["--bg", "--resume"]]

    def to(self, sid):
        return [c["argv"][-1] for c in self.sends() if c["argv"][2] == sid]

    def test_new_workflow_is_a_draft_with_start_and_goal(self):
        fid = self.ok("flow-new", {"project": "physics"})
        w = self.flow(fid)
        self.assertEqual(w["status"], "draft")
        self.assertEqual(sorted(n["id"] for n in w["nodes"]), ["goal", "start"])

    def test_coder_and_tester_pass_work_until_approved(self):
        W.set_state(simulate_bg=True, bg_replies=["Wrote add().", "FAIL: add(2, 2) gave 5.", "Fixed it.", "All pass.\n\n**APPROVED**"])
        fid = self.coder_tester()
        self.assertEqual(self.ok("flow-run", {"id": fid}), "Workflow started")
        w = self.wait(fid, lambda w: w["status"] == "finished", "finished")
        self.assertIn("Tester approved", w["note"])
        self.assertEqual(w["handoffs"], 3)
        self.assertEqual([(e["from"], e["to"]) for e in w["log"]],
                         [(None, "Coder"), ("Coder", "Tester"), ("Tester", "Coder"), ("Coder", "Tester"), ("Tester", "Goal")])
        coder, tester = self.to(A_SID), self.to(B_SID)
        self.assertEqual(len(coder), 2)
        self.assertEqual(len(tester), 2)
        self.assertIn("You are now the Coder", coder[0])
        self.assertIn("Your part: Write the code.", coder[0])
        self.assertIn("Your final reply is passed to: Tester", coder[0])
        self.assertIn("Never write APPROVED", coder[0])
        self.assertTrue(coder[0].endswith("Use calc.py."))
        self.assertIn("You decide when the goal is reached", tester[0])
        self.assertIn("From the Coder:\n\nWrote add().", tester[0])
        self.assertIn("Context and instructions: Run pytest.", tester[0])
        self.assertNotIn("You are now", coder[1])          # introduced once
        self.assertIn("FAIL: add(2, 2) gave 5.", coder[1])
        self.assertEqual({c["cwd"] for c in self.sends()}, {str(W.physics)})
        self.assertEqual(W.bots()[A_SID]["flow"], {"id": fid, "name": "Calc", "role": "Coder"})

    def test_one_bot_feeds_two(self):
        W.set_state(simulate_bg=True, bg_replies=["Built it.", "APPROVED", "Docs written."])
        fid = self.make([bot("a", A_SID, "Coder"), bot("b", B_SID, "Tester"), bot("c", C_SID, "Writer")],
                        [arrow("start", "a"), arrow("a", "b"), arrow("a", "c", "Document it.", passReply=False), arrow("b", "goal")])
        self.ok("flow-run", {"id": fid})
        self.wait(fid, lambda w: w["status"] == "finished", "finished")
        self.assertIn("Built it.", self.to(B_SID)[0])
        writer = self.to(C_SID)[0]
        self.assertNotIn("Built it.", writer)               # this arrow doesn't pass the reply
        self.assertTrue(writer.endswith("Document it."))

    def test_branches_that_end_finish_the_workflow(self):
        W.set_state(simulate_bg=True)
        fid = self.make([bot("a", A_SID, "Coder")], [arrow("start", "a")])
        self.ok("flow-run", {"id": fid})
        w = self.wait(fid, lambda w: w["status"] == "finished", "finished")
        self.assertIn("Every branch ended", w["note"])

    def test_handoff_limit_then_resume(self):
        W.set_state(simulate_bg=True)   # nobody ever approves
        fid = self.coder_tester(maxHandoffs=1)
        self.ok("flow-run", {"id": fid})
        w = self.wait(fid, lambda w: w["status"] == "finished", "the limit")
        self.assertIn("Stopped after 1 hand-offs", w["note"])
        self.assertEqual(len(self.sends()), 2)
        self.ok("flow-resume", {"id": fid, "maxHandoffs": 2})
        w = self.wait(fid, lambda w: w["status"] == "finished" and len(self.sends()) == 3, "one more hand-off")
        self.assertEqual(w["handoffs"], 2)

    def test_check_each_handoff_first(self):
        W.set_state(simulate_bg=True, bg_replies=["Wrote it.", "APPROVED"])
        fid = self.coder_tester(approve=True)
        self.ok("flow-run", {"id": fid})
        w = self.wait(fid, lambda w: w["status"] == "waiting", "waiting for you")
        self.assertEqual(self.to(B_SID), [])
        self.assertIn("Wrote it.", w["queue"][0]["text"])
        self.ok("flow-resume", {"id": fid, "texts": {"0": "Please test it well."}})
        self.wait(fid, lambda w: w["status"] == "finished", "finished")
        self.assertTrue(self.to(B_SID)[0].endswith("Please test it well."))

    def test_canvas_is_checked(self):
        fid = self.make([bot("a", A_SID, "Coder")],
                        [arrow("a", "a"), arrow("goal", "a"), arrow("a", "start"), arrow("x", "a"), arrow("start", "goal"), arrow("a", "goal")])
        self.assertEqual([(e["from"], e["to"]) for e in self.flow(fid)["edges"]], [("a", "goal")])
        self.fails("flow-run", {"id": fid}, "connect start")
        self.fails("flow-save", {"id": fid, "nodes": [bot("a", A_SID, "x"), bot("b", A_SID, "y")]}, "once")
        self.ok("flow-save", {"id": fid, "goal": "", "edges": [arrow("start", "a")], "nodes": [bot("a", A_SID, "Coder")]})
        self.fails("flow-run", {"id": fid}, "goal first")

    def test_bot_open_in_a_terminal_is_refused(self):
        fid = self.make([bot("a", S_SUB, "Coder")], [arrow("start", "a")])
        self.fails("flow-run", {"id": fid}, "open in a terminal")

    def test_while_running_only_places_change(self):
        fid = self.coder_tester(approve=True)   # simulate_bg off: the coder never answers
        self.ok("flow-run", {"id": fid})
        moved = [dict(bot("c", A_SID, "Coder"), x=777)]
        self.ok("flow-save", {"id": fid, "nodes": moved, "edges": []})
        w = self.flow(fid)
        self.assertEqual(len(w["edges"]), 4)
        self.assertEqual(next(n for n in w["nodes"] if n["id"] == "c")["x"], 777)
        self.fails("flow-run", {"id": fid}, "already running")

    def test_pause_stop_and_delete(self):
        fid = self.coder_tester()
        self.ok("flow-run", {"id": fid})
        self.fails("flow-delete", {"id": fid}, "stop the workflow first")
        self.ok("flow-pause", {"id": fid})
        self.assertEqual(self.flow(fid)["status"], "paused")
        self.assertIn("stopped", self.ok("flow-stop", {"id": fid}))
        self.assertEqual(self.flow(fid)["status"], "stopped")
        self.assertIn("removed", self.ok("flow-delete", {"id": fid}))
        self.assertEqual(W.config()["workflows"], [])

    def test_arrow_conditions_route_the_reply(self):
        # The Tester's reply goes to the Coder only if it reports FAIL, and to the Writer only if it doesn't.
        W.set_state(simulate_bg=True, bg_replies=["Wrote it.", "2 tests FAIL.", "Fixed.", "All good now.", "Docs done."])
        fid = self.make([bot("c", A_SID, "Coder"), bot("t", B_SID, "Tester"), bot("w", C_SID, "Writer")],
                        [arrow("start", "c"), arrow("c", "t"),
                         dict(arrow("t", "c"), when="contains", match="fail"),
                         dict(arrow("t", "w"), when="not-contains", match="FAIL")])
        self.ok("flow-run", {"id": fid})
        w = self.wait(fid, lambda w: w["status"] == "finished", "finished")
        self.assertEqual(len(self.to(A_SID)), 2)   # back to the Coder once, after the failure
        self.assertEqual(len(self.to(C_SID)), 1)   # the Writer only after "All good now."
        self.assertIn("All good now.", self.to(C_SID)[0])
        self.assertEqual(w["log"][2]["edges"], ["t-c"])
        self.assertEqual(w["log"][4]["edges"], ["t-w"])

    def test_ask_me_on_one_arrow(self):
        W.set_state(simulate_bg=True, bg_replies=["Wrote it.", "FAIL", "Fixed.", "APPROVED"])
        fid = self.coder_tester()
        w = self.flow(fid)
        edges = [dict(e, approve=e["id"] == "t-c") for e in w["edges"]]
        self.ok("flow-save", {"id": fid, "edges": edges, "nodes": w["nodes"]})
        self.ok("flow-run", {"id": fid})
        w = self.wait(fid, lambda w: w["status"] == "waiting", "waiting at the Tester -> Coder arrow")
        self.assertEqual([q["edge"] for q in w["queue"]], ["t-c"])
        self.assertEqual(len(self.to(B_SID)), 1)   # Coder -> Tester went without asking
        self.ok("flow-resume", {"id": fid})
        self.wait(fid, lambda w: w["status"] == "finished", "finished")

    def test_conditions_are_cleaned(self):
        fid = self.make([bot("a", A_SID, "Coder")], [dict(arrow("start", "a"), when="contains", match="x", approve=True),
                                                     dict(arrow("a", "goal"), when="weird", approve=True)])
        e = self.flow(fid)["edges"]
        self.assertEqual([(x["when"], x["approve"]) for x in e], [("always", False), ("always", False)])


# ---------------------------------------------------------------- deleting a bot
class DeleteBot(Base):
    OTHER = "99999999-9999-4999-8999-999999999999"

    def seed(self, sid):
        """Give the session everything Claude Code keeps for one: extra folders, a job record, plans, history lines."""
        c = W.home / ".claude"
        convo = W.session_path(sid, W.physics)
        for f in (convo.with_suffix("") / "subagents" / "agent-1.jsonl", c / "file-history" / sid / "abc@v1",
                  c / "session-env" / sid / "env", c / "todos" / f"{sid}-agent-{sid}.json", c / "plans" / f"plan-of-{sid}.md",
                  c / "file-history" / self.OTHER / "keep@v1", c / "paste-cache" / "shared.txt"):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
        for job, owner in (("aaaa1111", sid), ("bbbb2222", self.OTHER)):
            (c / "jobs" / job).mkdir(parents=True)
            (c / "jobs" / job / "state.json").write_text(json.dumps({"sessionId": owner}))
        rows = [{"display": "mine 1", "sessionId": sid}, {"display": "other", "sessionId": self.OTHER},
                {"display": "mine 2", "sessionId": sid}, {"display": "old line without a session"}]
        (c / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        return c

    def test_delete_erases_what_claude_keeps_for_that_bot_only(self):
        c = self.seed(S_PHYS)
        cfg = W.config(); cfg["bots"][S_PHYS] = {"name": "Newton"}; cfg["sessions"][S_PHYS] = "sub"; W.set_config(cfg)
        out = self.ok("delete", {"sessionId": S_PHYS})
        self.assertIn("2 lines of prompt history", out)
        self.assertNotIn(S_PHYS, W.bots())
        self.assertEqual([p for p in c.rglob("*") if S_PHYS in str(p)], [])
        self.assertEqual([json.loads(l)["display"] for l in (c / "history.jsonl").read_text().splitlines()],
                         ["other", "old line without a session"])
        for kept in (c / "file-history" / self.OTHER / "keep@v1", c / "jobs" / "bbbb2222" / "state.json", c / "paste-cache" / "shared.txt"):
            self.assertTrue(kept.exists(), kept)
        self.assertNotIn(S_PHYS, W.config()["bots"])
        self.assertNotIn(S_PHYS, W.config()["sessions"])
        self.assertIn(S_SUB, W.bots())  # other bots are untouched

    def test_links_out_of_the_claude_folder_are_not_followed(self):
        outside = W.root / "outside"; outside.mkdir(); (outside / "precious.txt").write_text("keep me")
        link = W.home / ".claude" / "file-history" / S_PHYS
        link.parent.mkdir(parents=True, exist_ok=True); link.symlink_to(outside)
        self.ok("delete", {"sessionId": S_PHYS})
        self.assertFalse(link.is_symlink())
        self.assertEqual((outside / "precious.txt").read_text(), "keep me")

    def test_background_bot_is_stopped_and_removed_from_claude_first(self):
        self.ok("delete", {"sessionId": S_WAIT})
        argv = [c["argv"][:2] for c in W.actions()]
        self.assertIn(["stop", "bg-wait"], argv)
        self.assertIn(["rm", "bg-wait"], argv)
        self.assertNotIn(S_WAIT, W.bots())

    def test_refuses_bots_that_are_busy_open_or_in_a_workflow(self):
        self.fails("delete", {"sessionId": S_SUB}, "open in a terminal")
        self.fails("delete", {"sessionId": S_BUSY}, "still working")
        fid = self.ok("flow-new", {"project": "physics", "name": "Pair"})
        self.ok("flow-save", {"id": fid, "nodes": [{"id": "a", "kind": "bot", "sid": S_PHYS, "role": "Coder", "x": 1, "y": 1}], "edges": []})
        self.fails("delete", {"sessionId": S_PHYS}, 'part of the workflow "Pair"')
        self.assertIn(S_PHYS, W.bots())
        for sid in (S_SUB, S_BUSY, S_PHYS):
            self.assertTrue(any(W.home.joinpath(".claude", "projects").glob(f"*/{sid}.jsonl")), sid)

    def test_failed_claude_rm_keeps_everything(self):
        W.set_state(responses={"rm": {"out": "Worktree has unpushed commits", "code": 1}})
        self.fails("delete", {"sessionId": S_NIGHT}, "never pushed")
        self.assertIn(S_NIGHT, W.bots())

    def test_a_bot_whose_own_copy_holds_work_is_deleted_only_when_asked(self):
        out = ("kept bg-night — its worktree is still at “/r/.claude/worktrees/x”\n  1 unpushed commit on “worktree-x”: f09d712. "
               "push it and run 'claude rm bg-night' again, or discard the worktree and its commits: claude rm bg-night --discard-unpushed f09d@abc")
        W.set_state(responses={"rm": {"out": out, "code": 1}})
        self.fails("delete", {"sessionId": S_NIGHT}, "in its own copy (worktree-x)")
        self.assertIn(S_NIGHT, W.bots())
        W.clear_calls()
        self.fails("delete", {"sessionId": S_NIGHT, "discardCopy": True}, "")  # the fake keeps refusing
        self.assertEqual(W.actions()[-1]["argv"], ["rm", "bg-night", "--discard-unpushed", "f09d@abc"])

    def test_lead_and_unknown_sessions_cannot_be_deleted(self):
        self.fails("delete", {"sessionId": S_MASTER}, "not found")
        self.fails("delete", {"sessionId": "../../etc"}, "not found")

    def pair(self, status):
        """A workflow Start → Coder (S_PHYS) → Tester (S_WAIT) → Goal, in the given status, with a queued hand-off."""
        fid = self.ok("flow-new", {"project": "physics", "name": "Pair"})
        self.ok("flow-save", {"id": fid, "goal": "Done", "nodes": [
            {"id": "a", "kind": "bot", "sid": S_PHYS, "role": "Coder", "x": 1, "y": 1},
            {"id": "b", "kind": "bot", "sid": S_WAIT, "role": "Tester", "x": 2, "y": 2}],
            "edges": [{"from": "start", "to": "a"}, {"from": "a", "to": "b"}, {"from": "b", "to": "a"}, {"from": "b", "to": "goal"}]})
        cfg = W.config()
        w = next(x for x in cfg["workflows"] if x["id"] == fid)
        w.update(status=status, queue=[{"edge": 1, "to": "a", "from": "b", "text": "fix it", "ok": False}], active={"a": {"turns": 1, "since": 0}})
        W.set_config(cfg)
        return fid

    def test_delete_takes_the_bot_out_of_a_workflow_that_is_not_running(self):
        fid = self.pair("paused")
        out = self.ok("delete", {"sessionId": S_PHYS, "removeFromFlows": True})
        self.assertIn('took it out of "Pair"', out)
        w = next(x for x in W.config()["workflows"] if x["id"] == fid)
        self.assertEqual([n["sid"] for n in w["nodes"] if n.get("kind") == "bot"], [S_WAIT])
        self.assertEqual([(e["from"], e["to"]) for e in w["edges"]], [("b", "goal")])
        self.assertEqual((w["queue"], w["active"]), ([], {}))
        self.assertNotIn(S_PHYS, W.bots())

    def test_a_running_workflow_must_be_paused_first(self):
        for status in ("running", "needs-you", "waiting"):
            fid = self.pair(status)
            self.fails("delete", {"sessionId": S_PHYS, "removeFromFlows": True}, "pause or stop it first")
            w = next(x for x in W.config()["workflows"] if x["id"] == fid)
            self.assertEqual(len(w["nodes"]), 4)
        self.assertIn(S_PHYS, W.bots())


# ---------------------------------------------------------------- context: what bots read, reach and remember
class Context(Base):
    def put(self, f, text):
        f = Path(f)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        self.addCleanup(lambda: f.unlink(missing_ok=True))
        return f

    def view(self):
        code, res = W.get("/api/context?project=physics")
        self.assertEqual(code, 200, res)
        return res

    def memdir(self):
        return W.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(W.physics)) / "memory"

    def test_lists_the_notes_every_bot_loads_and_those_that_load_later(self):
        self.put(W.physics / "CLAUDE.md", "# Physics\nUse SI units.\n")
        self.put(W.home / "work" / "CLAUDE.md", "above")
        self.put(W.home / ".claude" / "CLAUDE.md", "global")
        self.put(W.sub / "CLAUDE.md", "sub notes")
        notes = {n["path"]: (n["kind"], n["when"]) for n in self.view()["notes"]}
        self.assertEqual(notes[str(W.physics / "CLAUDE.md")], ("project", "start"))
        self.assertEqual(notes[str(W.home / "work" / "CLAUDE.md")], ("above", "start"))
        self.assertEqual(notes[str(W.home / ".claude" / "CLAUDE.md")], ("global", "start"))
        self.assertEqual(notes[str(W.sub / "CLAUDE.md")], ("folder", "later"))

    def test_memory_notes_are_listed_read_and_forgotten(self):
        d = self.memdir()
        self.put(d / "MEMORY.md", "- [Units](units.md) — SI only\n- [Other](other.md) — x\n")
        self.put(d / "units.md", "---\nname: units\ndescription: Always SI units\n---\nUse metres.\n")
        mem = self.view()["memory"]
        self.assertTrue(mem["enabled"])
        units = next(f for f in mem["files"] if f["name"] == "units.md")
        self.assertEqual(units["description"], "Always SI units")
        code, res = W.get("/api/context-file?project=physics&path=" + str(d / "units.md"))
        self.assertIn("Use metres.", res["text"])
        self.ok("memory-forget", {"project": "physics", "name": "units.md"})
        self.assertFalse((d / "units.md").exists())
        self.assertEqual((d / "MEMORY.md").read_text(), "- [Other](other.md) — x\n")
        self.fails("memory-forget", {"project": "physics", "name": "MEMORY.md"}, "unknown")
        self.fails("memory-forget", {"project": "physics", "name": "../../settings.json"}, "unknown")

    def test_memory_pop_up_reads_and_forgets_by_folder(self):
        d = self.memdir()
        self.put(d / "MEMORY.md", "- [Units](units.md) — SI only\n")
        self.put(d / "units.md", "---\nname: units\ndescription: Always SI units\ntype: feedback\n---\nUse metres.\n")
        code, m = W.get("/api/memory?dir=" + str(d))
        self.assertEqual(code, 200, m)
        self.assertEqual(m["files"], [{"name": "units.md", "title": "units", "description": "Always SI units", "type": "feedback", "text": "Use metres."}])
        self.ok("memory-forget", {"dir": str(d), "name": "units.md"})
        self.assertFalse((d / "units.md").exists())
        self.assertEqual((d / "MEMORY.md").read_text(), "")
        for bad in (str(W.physics), "/etc", str(W.home / ".claude"), str(d) + "/../../.."):
            self.assertEqual(W.get("/api/memory?dir=" + bad)[0], 404, bad)
            self.fails("memory-forget", {"dir": bad, "name": "units.md"}, "not a memory folder")

    def test_only_context_files_can_be_read(self):
        secret = self.put(W.physics / "secret.txt", "no")
        for path in (str(secret), "/etc/passwd", str(W.home / ".claude" / "settings.json")):
            code, res = W.get("/api/context-file?project=physics&path=" + path)
            self.assertEqual(code, 404, path)

    def test_teach_every_bot_adds_to_claude_md(self):
        f = self.put(W.physics / "CLAUDE.md", "# Physics\n")
        self.ok("context-note", {"project": "physics", "text": "Mark  answers\nout of 10"})
        self.ok("context-note", {"project": "physics", "text": "Use SI units"})
        self.assertEqual(f.read_text(), "# Physics\n\n## Notes from Blip\n- Mark answers out of 10\n- Use SI units\n")
        self.fails("context-note", {"project": "physics", "text": "  "}, "write what")

    def test_shared_links_reach_new_bots_and_messages(self):
        target = "https://example.com"
        self.ok("context-share", {"project": "physics", "target": "~/work/physics/notes.txt", "share": True})
        self.assertTrue(W.config()["projects"][0]["links"][0]["share"])
        # saving the project in the editor (which doesn't know about sharing) keeps it
        self.ok("project-save", {"id": "physics", "name": "Physics", "folder": "~/work/physics",
                                 "links": [{"label": "Notes", "target": "~/work/physics/notes.txt"}, {"label": "Site", "target": target}]})
        links = W.config()["projects"][0]["links"]
        self.assertEqual([l["share"] for l in links], [True, False])
        self.ok("new", {"task": "Write a paper", "cwd": str(W.physics)})
        argv = W.actions()[-1]["argv"]
        extra = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("Notes: ~/work/physics/notes.txt", extra)
        self.assertNotIn(target, extra)
        self.ok("new", {"task": "No context please", "cwd": str(W.physics), "shareContext": False})
        self.assertNotIn("notes.txt", " ".join(W.actions()[-1]["argv"]))  # only the note about its keys
        self.ok("message", {"sessionId": S_PHYS, "text": "Next"})
        self.assertIn("--append-system-prompt", W.actions()[-1]["argv"])

    def test_reach_is_saved_in_local_claude_settings(self):
        f = W.physics / ".claude" / "settings.local.json"
        self.addCleanup(lambda: (f.unlink(missing_ok=True), f.parent.rmdir() if f.parent.exists() and not any(f.parent.iterdir()) else None))
        self.put(f, json.dumps({"model": "x", "permissions": {"allow": ["Bash(npm test:*)", "Read(//tmp/**)"], "deny": ["Bash(rm:*)"]}}))
        self.ok("reach-save", {"project": "physics", "dirs": [str(W.misc)], "deny": ["Bash(rm:*)", "Read(./secrets/**)"],
                               "allow": ["Read(//tmp/**)", "Bash(curl:*)"]})
        saved = json.loads(f.read_text())
        self.assertEqual(saved["model"], "x")
        self.assertEqual(saved["permissions"], {"additionalDirectories": [str(W.misc)], "deny": ["Bash(rm:*)", "Read(./secrets/**)"],
                                                "allow": ["Read(//tmp/**)"]})  # approvals can only be taken back
        reach = self.view()["reach"]
        self.assertIn({"value": str(W.misc), "source": "local"}, reach["dirs"])
        self.fails("reach-save", {"project": "physics", "dirs": ["/no/such/folder"]}, "not a folder")
        self.fails("reach-save", {"project": "physics", "deny": ["Bash(evil)"]}, "not a rule")

    def test_knows_what_a_bot_loaded_read_and_changed(self):
        p = str(W.physics)
        tool = lambda name, **inp: {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": name, "input": inp}], "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 20}}}
        W.write_session(S_PHYS, p, [
            {"type": "attachment", "cwd": p, "attachment": {"type": "instructions", "files": [{"path": p + "/CLAUDE.md", "type": "Project", "content": "x"}]}},
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Write ten MCQs"}},
            tool("Read", file_path=p + "/notes.txt"), tool("Read", file_path=p + "/notes.txt"), tool("Read", file_path="/etc/hosts"),
            tool("Edit", file_path=p + "/paper.md"), tool("Bash", command="ls"), tool("WebSearch", query="waves"),
            tool("Read", file_path=f"/tmp/claude-1000/-x/{S_PHYS}/scratchpad/shot.png")])
        code, k = W.get("/api/knows?id=" + S_PHYS)
        self.assertEqual(code, 200, k)
        self.assertEqual(k["task"], "Write ten MCQs")
        self.assertEqual(k["loaded"], [{"path": p + "/CLAUDE.md", "type": "Project"}])
        self.assertEqual(k["read"], [{"path": "/etc/hosts", "times": 1, "where": "outside"}, {"path": p + "/notes.txt", "times": 2, "where": "inside"},
                                     {"path": f"/tmp/claude-1000/-x/{S_PHYS}/scratchpad/shot.png", "times": 1, "where": "scratch"}])
        self.assertEqual(k["start"], p)
        self.assertEqual(k["changed"], [{"path": p + "/paper.md", "times": 1, "where": "inside"}])
        self.assertEqual((k["commands"], k["web"], k["tokens"]), (1, 1, 1025))
        self.assertEqual(W.get("/api/knows?id=../../x")[0], 404)


    def test_knows_what_fills_the_memory_window(self):
        p = str(W.physics)
        call = lambda mid, total, *uses: {"type": "assistant", "cwd": p, "message": {"id": mid, "role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{mid}{i}", "name": n, "input": inp} for i, (n, inp) in enumerate(uses)] or [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 0, "cache_read_input_tokens": total}}}
        W.write_session(S_PHYS, p, [
            {"type": "attachment", "cwd": p, "attachment": {"type": "skill_listing", "content": "s" * 8000, "skillCount": 12}},
            {"type": "attachment", "cwd": p, "attachment": {"type": "instructions", "files": [{"path": p + "/CLAUDE.md", "content": "n" * 4000}]}},
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Mark the papers"}},
            call("a", 20000, ("Read", {"file_path": p + "/paper.pdf"})),
            call("b", 32000, ("Bash", {"command": "ls"})),
            call("c", 33000)])
        f = W.get("/api/knows?id=" + S_PHYS)[1]["fill"]
        self.assertEqual(f["start"], 20000)
        self.assertEqual(f["setup"], [{"what": "Claude Code's own instructions and tools", "tokens": 17000},
                                      {"what": "12 skills it can use", "tokens": 2000}, {"what": "Notes (CLAUDE.md)", "tokens": 1000}])
        self.assertEqual(f["steps"], [{"what": "Read paper.pdf", "tokens": 12000}, {"what": "Bash ls", "tokens": 1000}])
        self.assertEqual(f["rest"], 0)

    def test_chat_shows_slash_commands_and_the_clis_answer(self):
        p = str(W.physics)
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Hi"}},
            {"type": "system", "subtype": "local_command", "cwd": p, "content": "<command-name>/mcp</command-name>\n<command-message>mcp</command-message>\n<command-args></command-args>"},
            {"type": "system", "subtype": "local_command", "cwd": p, "content": "<local-command-stdout>Can't open MCP settings while no terminal is attached.</local-command-stdout>"}])
        msgs = W.get("/api/transcript?id=" + S_PHYS)[1]["messages"]
        self.assertEqual([(m["role"], m["text"]) for m in msgs[-2:]],
                         [("user", "/mcp"), ("cli", "Can't open MCP settings while no terminal is attached.")])

    def test_chat_shows_the_newest_plan_and_hides_the_clis_filler(self):
        p, plan = str(W.physics), str(W.home / ".claude" / "plans" / "x.md")
        use = lambda i, name, **inp: {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Plan it"}},
            use("w1", "Write", file_path=plan, content="# Old plan"), use("w2", "Write", file_path=plan, content="# New plan"),
            use("e1", "ExitPlanMode", plan="# Old plan", planFilePath=plan),
            {"type": "user", "cwd": p, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1", "content": "interrupted", "is_error": True}]}},
            {"type": "assistant", "cwd": p, "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}}])
        msgs = W.get("/api/transcript?id=" + S_PHYS)[1]["messages"]
        self.assertEqual(msgs[-1]["asks"][0]["plan"], "# New plan")
        W.write_session(S_PHYS, p, [  # newer CLIs send it empty: the newest plan file it wrote
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Plan it"}},
            use("w1", "Write", file_path=plan, content="# Only plan"), use("e1", "ExitPlanMode")])
        self.assertEqual(W.get("/api/transcript?id=" + S_PHYS)[1]["messages"][-1]["asks"][0]["plan"], "# Only plan")
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Plan it"}},
            use("w1", "Write", file_path=plan, content="# Old plan"), use("w2", "Write", file_path=plan, content="# New plan"),
            use("e1", "ExitPlanMode", plan="# Old plan", planFilePath=plan),
            {"type": "user", "cwd": p, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1", "content": "interrupted", "is_error": True}]}},
            {"type": "assistant", "cwd": p, "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}}])
        msgs = W.get("/api/transcript?id=" + S_PHYS)[1]["messages"]
        self.assertNotIn("answer", msgs[-1]["asks"][0])  # still open: an interrupted call isn't an answer
        self.assertNotIn("No response requested.", json.dumps(msgs))
        k = W.get("/api/knows?id=" + S_PHYS)[1]
        self.assertEqual(k["changed"][0]["where"], "scratch")  # its plan file is not one of your files

    def test_knows_leaves_out_refused_edits_and_finds_its_worktree(self):
        p = str(W.physics)
        tree = p + "/.claude/worktrees/fix"
        use = lambda i, tool, **inp: {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": tool, "input": inp}]}}
        res = lambda i, text, err=False: {"type": "user", "cwd": p, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": text, "is_error": err}]}}
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Fix it"}},
            use("a", "Write", file_path=p + "/x.txt", content="1"), res("a", "Call EnterWorktree first", True),
            use("b", "EnterWorktree", name="fix"), res("b", "Created worktree at “" + tree + "” on branch “worktree-fix”. The session is now working in the worktree."),
            {"type": "attachment", "cwd": tree, "attachment": {"type": "environment", "snapshot": {"workingDirectory": tree, "isWorktree": True}}},
            use("c", "Write", file_path=tree + "/x.txt", content="1"), res("c", "File created")])
        k = W.get("/api/knows?id=" + S_PHYS)[1]
        self.assertEqual([r["path"] for r in k["changed"]], [tree + "/x.txt"])
        self.assertEqual(k["worktree"], {"path": tree, "branch": "worktree-fix"})

    def test_chat_shows_a_question_with_options_and_its_answer(self):
        p = str(W.physics)
        ask = {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": [{"question": "Which week?", "header": "Week",
               "multiSelect": False, "options": [{"label": "This week", "description": "Mon to Sun"}, {"label": "Next week"}]}]}}
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Plan my week"}},
            {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [{"type": "text", "text": "Let me ask."}]}},
            {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [ask]}}])
        msgs = W.get("/api/transcript?id=" + S_PHYS)[1]["messages"]
        self.assertEqual(msgs[-1]["text"], "Let me ask.")
        a = msgs[-1]["asks"][0]
        self.assertEqual((a["id"], a["questions"][0]["header"], [o["label"] for o in a["questions"][0]["options"]]), ("q1", "Week", ["This week", "Next week"]))
        self.assertNotIn("answer", a)  # still open
        W.write_session(S_PHYS, p, [
            {"type": "user", "cwd": p, "message": {"role": "user", "content": "Plan my week"}},
            {"type": "assistant", "cwd": p, "message": {"role": "assistant", "content": [ask]}},
            {"type": "user", "cwd": p, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "q1", "content": "This week"}]}}])
        self.assertEqual(W.get("/api/transcript?id=" + S_PHYS)[1]["messages"][-1]["asks"][0]["answer"], "This week")


# ---------------------------------------------------------------- live updates (Claude Code hooks)
class Live(Base):
    SIDS = (S_PHYS, S_SUB, S_WAIT, S_BUSY, S_NIGHT)

    def setUp(self):
        super().setUp()
        self.watch = http.client.HTTPConnection("127.0.0.1", W.port, timeout=5)  # a page is open
        self.watch.request("GET", "/api/live", headers={"Host": "localhost"})
        self.watch_res = self.watch.getresponse()
        self.watch_res.fp.readline()

    def unwatch(self):
        self.watch_res.close()
        self.watch.close()
        time.sleep(0.3)

    def tearDown(self):
        for sid in self.SIDS:  # forget what the hooks said, so other tests see plain states
            self.hook("SessionEnd", sid)
        self.unwatch()

    def hook(self, event, sid, **kw):
        code, res = W.request("POST", "/api/hook", {"hook_event_name": event, "session_id": sid, "cwd": str(W.misc), **kw})
        self.assertEqual(code, 200, res)
        return res["output"]

    def ask_in_thread(self, sid, **kw):
        box = {}
        t = threading.Thread(target=lambda: box.update(out=self.hook("PermissionRequest", sid, **kw)))
        t.start()
        for _ in range(100):
            ask = W.bots()[sid].get("ask")
            if ask:
                return t, box, ask
            time.sleep(0.05)
        self.fail("the ask never showed up")

    def test_tool_use_shows_what_it_is_doing(self):
        self.hook("PreToolUse", S_BUSY, tool_name="Edit", tool_input={"file_path": str(W.misc / "printer.py")})
        b = W.bots()[S_BUSY]
        self.assertEqual(b["state"], "working")
        self.assertEqual(b["now"]["doing"], "editing printer.py")
        self.hook("PreToolUse", S_BUSY, tool_name="Bash", tool_input={"command": "npm test\nsecond line"})
        self.assertEqual(W.bots()[S_BUSY]["now"]["doing"], "running npm test")
        self.hook("Stop", S_BUSY, last_assistant_message="All fixed.")
        b = W.bots()[S_BUSY]
        self.assertEqual(b["state"], "done")  # background and finished
        self.assertEqual(b["now"]["last"], "All fixed.")
        self.assertTrue(b["now"]["finished"])

    def test_helpers_are_counted(self):
        self.hook("SubagentStart", S_WAIT)
        self.hook("SubagentStart", S_WAIT)
        self.hook("SubagentStop", S_WAIT)
        self.assertEqual(W.bots()[S_WAIT]["now"]["helpers"], 1)

    def test_ignores_bad_ids_unknown_events_and_lead_bots(self):
        self.assertEqual(self.hook("PreToolUse", "not-a-session"), {})
        self.assertEqual(self.hook("Whatever", S_WAIT), {})
        self.hook("PreToolUse", S_WAIT, tool_name="Read", cwd=str(W.blip_home / "master"))
        self.assertNotIn("now", W.bots()[S_WAIT])

    def test_hook_needs_the_header(self):
        code, _ = W.request("POST", "/api/hook", {"hook_event_name": "Stop", "session_id": S_WAIT}, headers={"X-Blip": "0"})
        self.assertEqual(code, 403)

    def test_background_ask_waits_for_allow(self):
        t, box, ask = self.ask_in_thread(S_BUSY, tool_name="Bash", tool_input={"command": "rm -rf build", "description": "Clean"})
        self.assertEqual(ask["where"], "blip")
        self.assertEqual(ask["what"]["verb"], "Run")
        self.assertEqual(ask["what"]["target"], "rm -rf build")
        self.assertEqual(W.bots()[S_BUSY]["state"], "needs-you")
        self.assertTrue(t.is_alive())  # still waiting for the answer
        self.ok("ask-answer", {"id": ask["id"], "choice": "allow"})
        t.join(5)
        self.assertEqual(box["out"]["hookSpecificOutput"]["decision"], {"behavior": "allow"})
        self.assertNotIn("ask", W.bots()[S_BUSY])
        self.fails("ask-answer", {"id": ask["id"], "choice": "allow"}, "already answered")

    def test_an_empty_plan_request_shows_the_plan_file_of_that_bot(self):
        plans = W.home / ".claude" / "plans"
        plans.mkdir(parents=True, exist_ok=True)
        (plans / f"calm-lake-of-{S_BUSY}.md").write_text("# Review the calendar")
        try:  # newer CLIs send ExitPlanMode with no plan and no file
            t, box, ask = self.ask_in_thread(S_BUSY, tool_name="ExitPlanMode", tool_input={})
            self.assertEqual(ask["what"]["plan"], "# Review the calendar")
            self.ok("ask-answer", {"id": ask["id"], "choice": "deny"})
            t.join(5)
        finally:
            (plans / f"calm-lake-of-{S_BUSY}.md").unlink()

    def test_always_passes_the_suggested_rules(self):
        rule = {"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "npm test"}], "behavior": "allow",
                "destination": "localSettings"}
        t, box, ask = self.ask_in_thread(S_BUSY, tool_name="Bash", tool_input={"command": "npm test"}, permission_suggestions=[rule])
        self.assertTrue(ask["always"])
        self.ok("ask-answer", {"id": ask["id"], "choice": "always"})
        t.join(5)
        self.assertEqual(box["out"]["hookSpecificOutput"]["decision"], {"behavior": "allow", "updatedPermissions": [rule]})

    def test_a_reply_answers_the_ask_with_no(self):
        t, box, ask = self.ask_in_thread(S_BUSY, tool_name="Write", tool_input={"file_path": str(W.misc / "x.txt"), "content": "hi"})
        self.assertEqual(ask["what"]["target"], "x.txt")
        self.assertTrue(ask["what"]["new"])
        W.clear_calls()
        self.assertIn("answer", self.ok("message", {"sessionId": S_BUSY, "text": "Use y.txt instead"}))
        t.join(5)
        self.assertEqual(box["out"]["hookSpecificOutput"]["decision"], {"behavior": "deny", "message": "Use y.txt instead"})
        self.assertEqual(W.actions(), [])  # no stop or resume: the waiting bot just got its answer

    def test_edit_ask_shows_the_change(self):
        t, box, ask = self.ask_in_thread(S_BUSY, tool_name="Edit", tool_input={
            "file_path": str(W.misc / "a.py"), "old_string": "x = 1", "new_string": "x = 2"})
        self.assertEqual(ask["what"]["diff"], [{"old": "x = 1", "new": "x = 2"}])
        self.ok("ask-answer", {"id": ask["id"], "choice": "deny"})
        t.join(5)
        self.assertEqual(box["out"]["hookSpecificOutput"]["decision"]["behavior"], "deny")

    def test_terminal_bot_ask_is_only_shown(self):
        out = self.hook("PermissionRequest", S_SUB, tool_name="Bash", tool_input={"command": "make"})
        self.assertEqual(out, {})  # its own prompt shows in its terminal at once
        ask = W.bots()[S_SUB]["ask"]
        self.assertEqual(ask["where"], "terminal")
        self.fails("ask-answer", {"id": ask["id"], "choice": "allow"}, "terminal")
        self.hook("PostToolUse", S_SUB, tool_name="Bash")  # answered there
        self.assertNotIn("ask", W.bots()[S_SUB])

    def test_opening_the_terminal_lets_go_of_the_ask(self):
        t, box, ask = self.ask_in_thread(S_BUSY, tool_name="Bash", tool_input={"command": "make"})
        self.ok("terminal", {"sessionId": S_BUSY})
        t.join(5)
        self.assertEqual(box["out"], {})  # no answer: Claude Code asks in the terminal as usual

    def test_live_stream_says_when_something_changed(self):
        conn = http.client.HTTPConnection("127.0.0.1", W.port, timeout=5)
        conn.request("GET", "/api/live", headers={"Host": "localhost"})
        r = conn.getresponse()
        self.assertEqual(r.getheader("Content-Type"), "text/event-stream")
        first = r.fp.readline()
        self.assertTrue(first.startswith(b"data: "))
        r.fp.readline()
        self.hook("PreToolUse", S_WAIT, tool_name="Read")
        self.assertTrue(r.fp.readline().startswith(b"data: "))
        r.close()
        conn.close()

    def test_hook_script_end_to_end(self):
        import subprocess, sys
        script = Path(__file__).resolve().parent.parent / "hook.py"
        ev = {"hook_event_name": "PermissionRequest", "session_id": S_BUSY, "cwd": str(W.misc),
              "tool_name": "Bash", "tool_input": {"command": "ls"}}
        p = subprocess.Popen([sys.executable, str(script), str(W.port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        p.stdin.write(json.dumps(ev)); p.stdin.close()
        for _ in range(100):
            ask = W.bots()[S_BUSY].get("ask")
            if ask:
                break
            time.sleep(0.05)
        self.ok("ask-answer", {"id": ask["id"], "choice": "allow"})
        self.assertEqual(json.loads(p.stdout.read())["hookSpecificOutput"]["decision"], {"behavior": "allow"})
        p.stdout.close()
        p.wait(5)
        # Blip not running: quiet, no output, success.
        q = subprocess.run([sys.executable, str(script), "1"], input=json.dumps({**ev, "hook_event_name": "Stop"}),
                           capture_output=True, text=True, timeout=10)
        self.assertEqual((q.returncode, q.stdout), (0, ""))


    def test_asks_are_not_held_when_no_page_is_open(self):
        self.unwatch()
        for _ in range(50):  # the server notices the page is gone when it next writes to it
            if W.get("/api/hooks")[1]["watchers"] == 0:
                break
            self.hook("Notification", S_WAIT, notification_type="idle_prompt")
            time.sleep(0.05)
        self.assertEqual(self.hook("PermissionRequest", S_BUSY, tool_name="Bash", tool_input={"command": "ls"}), {})
        self.assertEqual(W.bots()[S_BUSY]["ask"]["where"], "elsewhere")
        self.setUp()  # tearDown closes it again


class LiveSwitch(Base):
    def settings(self):
        return W.home / ".claude" / "settings.json"

    def test_on_and_off_keep_everything_else(self):
        mine = {"type": "command", "command": "~/bin/notify.sh"}
        self.settings().parent.mkdir(parents=True, exist_ok=True)
        self.settings().write_text(json.dumps({"model": "opus", "hooks": {"Stop": [{"hooks": [mine]}]}}))
        self.assertFalse(W.get("/api/hooks")[1]["on"])
        self.ok("live-set", {"on": True})
        s = json.loads(self.settings().read_text())
        self.assertEqual(s["model"], "opus")
        self.assertTrue(W.get("/api/hooks")[1]["on"])
        self.assertIn(mine, [h for g in s["hooks"]["Stop"] for h in g["hooks"]])
        ours = [h for g in s["hooks"]["PreToolUse"] for h in g["hooks"]]
        self.assertTrue(ours[0]["async"])
        self.assertIn("hook.py", ours[0]["command"])
        perm = s["hooks"]["PermissionRequest"][0]["hooks"][0]
        self.assertNotIn("async", perm)
        guard = s["hooks"]["PreToolUse"][1]
        self.assertEqual(guard["matcher"], "mcp__.*|WebFetch|WebSearch")
        self.assertTrue(guard["hooks"][0]["command"].endswith("guard 2>/dev/null || true"))
        self.assertNotIn("async", guard["hooks"][0])
        self.ok("live-set", {"on": True})  # twice: still one entry each (plus the key guard)
        self.assertEqual(len(json.loads(self.settings().read_text())["hooks"]["PreToolUse"]), 2)
        self.assertTrue((self.settings().parent / "settings.json.blip-backup").exists())
        self.ok("live-set", {"on": False})
        self.assertEqual(json.loads(self.settings().read_text()), {"model": "opus", "hooks": {"Stop": [{"hooks": [mine]}]}})

    def test_a_missing_hook_script_never_blocks_a_bot(self):
        self.ok("live-set", {"on": True})
        cmd = json.loads(self.settings().read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        import subprocess
        gone = cmd.replace("hook.py", "no-such-hook.py")
        r = subprocess.run(["sh", "-c", gone], input="{}", capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.ok("live-set", {"on": False})

    def test_a_hook_for_another_port_needs_turning_on_again(self):
        self.ok("live-set", {"on": True})
        s = json.loads(self.settings().read_text())
        for groups in s["hooks"].values():
            for g in groups:
                for h in g["hooks"]:
                    h["command"] = h["command"].replace(f" {W.port} ", " 9999 ")
        self.settings().write_text(json.dumps(s))
        st = W.get("/api/hooks")[1]
        self.assertEqual((st["on"], st["partial"], st["stale"]), (False, True, True))
        self.ok("live-set", {"on": True})
        self.assertTrue(W.get("/api/hooks")[1]["on"])
        self.ok("live-set", {"on": False})

    def test_broken_settings_are_left_alone(self):
        self.settings().parent.mkdir(parents=True, exist_ok=True)
        self.settings().write_text("{ not json")
        self.fails("live-set", {"on": True}, "isn't valid JSON")
        self.assertEqual(self.settings().read_text(), "{ not json")
        self.assertTrue(W.get("/api/hooks")[1]["broken"])


class Universal(Base):  # universal bots: defined once, a copy started in any project
    def tearDown(self):
        W.set_state(next_bg=None)
        for t in W.config().get("universal") or []:
            self.ok("universal-delete", {"id": t["id"]})

    def test_define_start_message_edit_delete(self):
        self.fails("universal-save", {"name": "Reviewer"}, "instructions")
        self.fails("universal-save", {"name": "R", "instructions": "x", "mode": "bypassPermissions"}, "permission mode")
        uid = self.ok("universal-save", {"name": "Reviewer", "role": "Reviews code for bugs", "instructions": "Look for bugs first.",
                                         "task": "Review the last change", "model": "haiku", "mode": "plan"})
        self.assertEqual(uid, "reviewer")
        # a copy in a project: its instructions in the system prompt, its model and mode, the project's details as the task
        W.set_state(next_bg=S_WAIT[:8])
        self.ok("new", {"task": "Review src/app.py, we use pytest", "cwd": str(W.misc), "universal": uid, "mode": ""})
        argv = W.actions()[-1]["argv"]
        self.assertEqual(nokeys(argv)[:7], ["--bg", "--permission-mode", "plan", "--model", "haiku", "-n", "Reviewer"])
        self.assertIn("Look for bugs first.", argv[argv.index("--append-system-prompt") + 1])
        self.assertEqual(argv[-1], "Review src/app.py, we use pytest")
        self.assertEqual(W.bots()[S_WAIT]["from"], uid)
        u = W.get("/api/bots")[1]["universal"][0]
        self.assertEqual((u["id"], u["bots"]), (uid, [S_WAIT]))
        # the class changes, every copy follows from its next message
        self.ok("universal-save", {"id": uid, "name": "Reviewer", "instructions": "Look for security holes first."})
        self.ok("message", {"sessionId": S_WAIT, "text": "Go on"})
        argv = next(c["argv"] for c in reversed(W.actions()) if "--resume" in c["argv"])
        self.assertIn("Look for security holes first.", argv[argv.index("--append-system-prompt") + 1])
        # removing it leaves its bots as ordinary bots
        self.ok("universal-delete", {"id": uid})
        self.assertNotIn("from", W.bots()[S_WAIT])
        self.assertFalse(W.config().get("made"))
        self.fails("new", {"task": "x", "cwd": str(W.misc), "universal": uid}, "gone")


class Connections(Base):  # what bots can reach, set up once; keys say who may use each
    LIST = "\n".join(["Checking MCP server health…", "",
        "claude.ai Google Calendar: https://calendarmcp.example/mcp - ✔ Connected",
        "plugin:engineering:slack: https://mcp.slack.example/mcp?token=abc (HTTP) - ! Needs authentication",
        "plugin:engineering:gmail:  (HTTP) - - Not configured",
        "notes: npx -y notes-mcp --api-key SECRET - ✔ Connected",
        "physnotes: https://user:pw@phys.example/mcp?k=1 (HTTP) - ✘ Failed to connect"])

    def setUp(self):
        super().setUp()
        (W.home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"notes": {"command": "npx"}},
            "projects": {str(W.physics.resolve()): {"mcpServers": {"physnotes": {"url": "x"}}}}}))
        W.set_state(responses={"mcp": {"out": self.LIST}})

    def tearDown(self):
        (W.home / ".claude.json").unlink(missing_ok=True)

    def test_lists_each_connection_with_its_status_and_no_secrets(self):
        d = W.get("/api/connections")[1]
        by = {(c["name"], c["project"]): c for c in d["list"]}
        cal = by[("claude.ai Google Calendar", None)]
        self.assertEqual((cal["id"], cal["scope"], cal["status"], cal["label"]), ("mcp:claude_ai_Google_Calendar", "account", "ok", "Google Calendar"))
        slack = by[("plugin:engineering:slack", None)]
        self.assertEqual((slack["status"], slack["scope"], slack["plugin"], slack["id"]), ("signin", "plugin", "engineering", "mcp:plugin_engineering_slack"))
        self.assertEqual(by[("plugin:engineering:gmail", None)]["status"], "unset")
        notes = by[("notes", None)]
        self.assertEqual((notes["scope"], notes["kind"], notes["host"]), ("user", "program", "npx"))
        phys = by[("physnotes", "physics")]  # its own project's server, checked in that folder
        self.assertEqual((phys["scope"], phys["status"], phys["host"]), ("local", "failed", "phys.example"))
        self.assertNotIn(("physnotes", None), by)
        self.assertEqual(d["list"][0]["status"], "signin")  # what needs you comes first
        for secret in ("SECRET", "token=abc", "pw@", "k=1", "calendarmcp"):
            self.assertNotIn(secret, json.dumps(d))
        self.assertEqual(set(d["chrome"]), {"id", "status"})

    def test_add_uses_the_clis_own_command_for_all_or_one_project(self):
        self.ok("conn-add", {"name": "github", "url": "https://api.example.com/mcp"})
        self.ok("conn-add", {"name": "files", "command": "npx -y 'files mcp'", "project": "physics"})
        [a, b] = [c for c in W.actions() if c["argv"][:2] == ["mcp", "add"]]
        self.assertEqual(a["argv"], ["mcp", "add", "--transport", "http", "-s", "user", "github", "https://api.example.com/mcp"])
        self.assertEqual(b["argv"], ["mcp", "add", "-s", "local", "files", "--", "npx", "-y", "files mcp"])
        self.assertEqual(Path(b["cwd"]).resolve(), W.physics.resolve())
        self.fails("conn-add", {"name": "bad name", "url": "https://x"}, "short name")
        self.fails("conn-add", {"name": "x", "url": "ftp://x"}, "")
        self.fails("conn-add", {"name": "x"}, "address")
        self.fails("conn-add", {"name": "x", "url": "https://x", "project": "nope"}, "unknown project")

    def test_remove_only_what_you_added_there(self):
        self.ok("conn-remove", {"name": "notes"})
        self.ok("conn-remove", {"name": "physnotes", "project": "physics"})
        rm = [c["argv"] for c in W.actions() if c["argv"][:2] == ["mcp", "remove"]]
        self.assertEqual(rm, [["mcp", "remove", "-s", "user", "notes"], ["mcp", "remove", "-s", "local", "physnotes"]])
        self.fails("conn-remove", {"name": "physnotes"}, "isn't one you added")
        self.fails("conn-remove", {"name": "claude.ai Gmail"}, "short name")

    def test_sign_in_opens_the_clis_connections_panel_in_a_terminal(self):
        self.ok("conn-signin", {"project": "physics"})
        [c] = W.calls("gnome-terminal")
        self.assertEqual(c["argv"][-2:], [W.env()["BLIP_CLAUDE"], "/mcp"])


class Keys(Base):  # which bot may use Chrome, web lookups and each connection
    def setUp(self):
        super().setUp()
        (W.home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"calendar": {"command": "x", "env": {"TOKEN": "secret-never-shown"}}},
            "claudeAiMcpEverConnected": ["claude.ai Gmail"]}))

    def tearDown(self):
        (W.home / ".claude.json").unlink(missing_ok=True)
        c = W.config()
        for p in c["projects"]:
            if p.get("keys"):
                self.ok("keys-save", {"scope": "project", "id": p["id"], "keys": {k: "" for k in p["keys"]}})
        bk = W.config().get("botKeys") or {}
        for sid in list(bk):
            if len(sid) == 36:
                self.ok("keys-save", {"scope": "bot", "id": sid, "keys": {k: "" for k in bk[sid]}})
        W.set_state(next_bg=None)

    def flags(self, argv):
        def after(f):
            return argv[argv.index(f) + 1].split(",") if f in argv else []
        return {"chrome": "--chrome" in argv, "deny": after("--disallowedTools"), "allow": after("--allowedTools"),
                "ask": json.loads(argv[argv.index("--settings") + 1])["permissions"]["ask"] if "--settings" in argv else []}

    def test_catalog_lists_names_only(self):
        j = W.get("/api/bots")[1]
        ids = [k["id"] for k in j["keyCatalog"]]
        self.assertEqual(ids[:2], ["chrome", "web"])
        self.assertIn("mcp:calendar", ids)
        self.assertIn("mcp:claude_ai_Gmail", ids)
        self.assertEqual(next(k for k in j["keyCatalog"] if k["id"] == "mcp:claude_ai_Gmail")["label"], "Gmail")
        self.assertNotIn("secret-never-shown", json.dumps(j))

    def test_new_bot_gets_only_web_by_default(self):
        self.ok("new", {"cwd": "~/misc", "task": "Go"})
        f = self.flags(W.actions()[-1]["argv"])
        self.assertFalse(f["chrome"])
        self.assertEqual(sorted(f["deny"]), ["mcp__calendar", "mcp__claude-in-chrome", "mcp__claude_ai_Gmail"])
        self.assertEqual(f["allow"], ["WebFetch", "WebSearch"])

    def test_bot_keys_are_used_on_its_next_message_and_capped_by_the_project(self):
        self.fails("keys-save", {"scope": "bot", "id": "nope", "keys": {}}, "Unknown bot")
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "on", "mcp:calendar": "ask", "mcp:made-up": "on"}})
        self.assertEqual(W.config()["botKeys"][S_PHYS], {"chrome": "on", "mcp:calendar": "ask"})
        b = W.bots()[S_PHYS]
        self.assertEqual(b["keys"], {"chrome": "on", "web": "on", "mcp:calendar": "ask"})
        self.ok("message", {"sessionId": S_PHYS, "text": "Next"})
        f = self.flags(W.actions()[-1]["argv"])
        self.assertTrue(f["chrome"])
        self.assertEqual(f["ask"], ["mcp__calendar"])
        self.assertIn("mcp__claude_ai_Gmail", f["deny"])
        # the project allows at most "ask" for Chrome and nothing from the calendar
        pid = W.bots()[S_PHYS]["project"]
        self.ok("keys-save", {"scope": "project", "id": pid, "keys": {"chrome": "ask", "mcp:calendar": "off"}})
        self.assertEqual(W.bots()[S_PHYS]["keys"], {"chrome": "ask", "web": "on"})
        self.ok("message", {"sessionId": S_PHYS, "text": "Again"})
        f = self.flags(W.actions()[-1]["argv"])
        self.assertTrue(f["chrome"])
        self.assertIn("mcp__claude-in-chrome", f["ask"])
        self.assertIn("mcp__calendar", f["deny"])
        # "" takes a choice back
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "", "mcp:calendar": ""}})
        self.assertNotIn(S_PHYS, W.config().get("botKeys") or {})

    def test_keys_chosen_when_starting_a_bot_stay_with_it(self):
        W.set_state(next_bg=S_WAIT[:8])
        self.ok("new", {"cwd": "~/misc", "task": "Plan my week", "keys": {"mcp:calendar": "on", "bogus": "on"}})
        self.assertIn("mcp__calendar", self.flags(W.actions()[-1]["argv"])["allow"])
        self.assertEqual(W.config()["botKeys"][S_WAIT[:8]], {"mcp:calendar": "on"})
        self.assertEqual(W.bots()[S_WAIT]["keys"].get("mcp:calendar"), "on")
        # saving keys later moves them to the bot's full id
        self.ok("keys-save", {"scope": "bot", "id": S_WAIT, "keys": {"chrome": "on"}})
        self.assertEqual(W.config()["botKeys"], {S_WAIT: {"mcp:calendar": "on", "chrome": "on"}})

    def test_universal_bot_keys_go_to_its_copies(self):
        uid = self.ok("universal-save", {"name": "Scheduler", "instructions": "Keep my calendar tidy."})
        self.ok("keys-save", {"scope": "universal", "id": uid, "keys": {"mcp:calendar": "ask", "web": "off"}})
        self.ok("new", {"cwd": "~/misc", "task": "Tidy next week", "universal": uid})
        f = self.flags(W.actions()[-1]["argv"])
        self.assertEqual(f["ask"], ["mcp__calendar"])
        self.assertIn("WebFetch", f["deny"])
        self.assertIn("Bash(curl:*)", f["deny"])  # not around it with curl either
        self.ok("universal-delete", {"id": uid})

    def test_a_bot_is_told_what_it_lacks_and_how_to_ask(self):
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"mcp:calendar": "on"}})
        self.ok("message", {"sessionId": S_PHYS, "text": "Next"})
        argv = W.actions()[-1]["argv"]
        note = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("You have no key for: Chrome, Gmail.", note)
        self.assertIn("[[key Gmail |", note)
        self.assertNotIn("calendar", note)

    def test_a_key_given_for_a_while_is_taken_back(self):
        self.fails("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "on"}, "for": "soon"}, "time")
        self.assertIn("1 h", self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "on"}, "for": 3600}))
        b = W.bots()[S_PHYS]
        self.assertEqual(b["keys"]["chrome"], "on")
        self.assertGreater(b["keyUntil"]["chrome"], time.time() * 1000 + 3500 * 1000)
        c = W.config()
        c["keyUntil"][S_PHYS]["chrome"] = int(time.time() * 1000) - 1  # its hour is up
        W.set_config(c)
        b = W.bots()[S_PHYS]
        self.assertNotIn("chrome", b["keys"])
        self.assertEqual(b["keyUntil"], {})
        self.ok("message", {"sessionId": S_PHYS, "text": "Next"})
        self.assertIn("--no-chrome", W.actions()[-1]["argv"])
        # given again without a time: it stays
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "on"}})
        self.assertNotIn(S_PHYS, W.config().get("keyUntil") or {})
        self.assertEqual(W.bots()[S_PHYS]["keys"]["chrome"], "on")

    def test_a_refusal_shows_in_the_bots_steps(self):
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"chrome": "off"}})
        W.request("POST", "/api/hook", {"hook_event_name": "UserPromptSubmit", "session_id": S_PHYS, "cwd": str(W.physics)})
        W.request("POST", "/api/hook", {"hook_event_name": "PreToolUse", "session_id": S_PHYS, "cwd": str(W.physics),
                                        "tool_name": "mcp__claude-in-chrome__navigate", "blip_guard": True})
        steps = W.bots()[S_PHYS]["now"]["steps"]
        self.assertEqual((steps[-1]["doing"], steps[-1]["ok"]), ("no key for Chrome", False))
        W.request("POST", "/api/hook", {"hook_event_name": "SessionEnd", "session_id": S_PHYS, "cwd": str(W.physics)})

    def test_deleting_a_bot_drops_its_keys(self):
        self.ok("keys-save", {"scope": "bot", "id": S_NIGHT, "keys": {"chrome": "on"}, "for": 600})
        c = W.config(); c["botKeys"][S_NIGHT[:8]] = {"web": "off"}; W.set_config(c)
        self.ok("delete", {"sessionId": S_NIGHT})
        c = W.config()
        self.assertFalse([k for k in c.get("botKeys") or {} if S_NIGHT.startswith(k)])
        self.assertNotIn(S_NIGHT, c.get("keyUntil") or {})

    def test_guard_only_enforces_keys_someone_chose(self):
        def guard(tool, sid=S_PHYS):
            return W.request("POST", "/api/hook", {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(W.physics),
                                                   "tool_name": tool, "blip_guard": True})[1]["output"]
        self.assertEqual(guard("mcp__claude_ai_Gmail__search"), {})  # nobody chose: a session you run yourself is left alone
        self.ok("keys-save", {"scope": "bot", "id": S_PHYS, "keys": {"mcp:claude_ai_Gmail": "off", "web": "ask"}})
        out = guard("mcp__claude_ai_Gmail__search")["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Gmail", out["permissionDecisionReason"])
        self.assertEqual(guard("WebFetch")["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(guard("Read"), {})
        # a project cap reaches every session in it, even ones Blip never started
        pid = W.bots()[S_PHYS]["project"]
        self.ok("keys-save", {"scope": "project", "id": pid, "keys": {"chrome": "off"}})
        other = "99999999-9999-4999-8999-999999999999"  # started in a terminal in that folder, unknown to Blip
        self.assertEqual(guard("mcp__claude-in-chrome__navigate", other)["hookSpecificOutput"]["permissionDecision"], "deny")


class MoreLive(Base):  # options for new bots, forks, memory window, blocks and steps
    def tearDown(self):
        W.request("POST", "/api/hook", {"hook_event_name": "SessionEnd", "session_id": S_BUSY, "cwd": str(W.misc)})

    def test_new_bot_with_mode_and_model(self):
        self.ok("new", {"task": "Go", "cwd": str(W.misc), "mode": "manual", "model": "haiku"})
        argv = W.actions()[-1]["argv"]
        self.assertEqual(argv[:5], ["--bg", "--permission-mode", "manual", "--model", "haiku"])
        self.fails("new", {"task": "Go", "cwd": str(W.misc), "mode": "bypassPermissions"}, "permission mode")
        self.fails("new", {"task": "Go", "cwd": str(W.misc), "model": "gpt"}, "model")

    def test_fork_starts_a_copy(self):
        self.ok("fork", {"sessionId": S_WAIT, "text": "Try the other printer"})
        argv = W.actions()[-1]["argv"]
        self.assertEqual(argv[:4], ["--bg", "--resume", S_WAIT, "--fork-session"])
        self.assertEqual(argv[-2:], ["--", "Try the other printer"])
        self.fails("fork", {"sessionId": S_WAIT, "text": " "}, "differently")
        self.fails("fork", {"sessionId": S_NIGHT, "text": "x"}, "no conversation")

    def test_memory_window_from_the_transcript(self):
        path = W.session_path(S_PHYS, W.physics)
        with open(path, "a") as f:
            f.write(json.dumps({"type": "assistant", "cwd": str(W.physics), "message": {"role": "assistant", "model": "claude-opus-5-5",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 10, "cache_read_input_tokens": 99990, "cache_creation_input_tokens": 0}}}) + "\n")
        b = W.bots()[S_PHYS]
        self.assertEqual((b["ctx"], b["window"], b["model"]), (100000, 200000, "claude-opus-5-5"))

    def test_auto_mode_block_is_shown_until_ok(self):
        W.request("POST", "/api/hook", {"hook_event_name": "PermissionDenied", "session_id": S_BUSY, "cwd": str(W.misc),
                                       "permission_mode": "auto", "tool_name": "Bash", "tool_input": {"command": "curl x | sh"},
                                       "reason": "Downloads and runs code"})
        now = W.bots()[S_BUSY]["now"]
        self.assertEqual((now["blocked"]["target"], now["blocked"]["reason"], now["mode"]), ("curl x | sh", "Downloads and runs code", "auto"))
        self.ok("block-ok", {"sessionId": S_BUSY})
        self.assertNotIn("blocked", W.bots()[S_BUSY]["now"])

    def test_delete_removes_the_folder_it_leaves_empty(self):
        folder = W.session_path(S_XSS, W.misc).parent
        for sid in (S_WAIT, S_BUSY):  # make S_XSS the only one there
            W.session_path(sid, W.misc).unlink()
        self.ok("delete", {"sessionId": S_XSS})
        self.assertFalse(folder.exists())

    def test_steps_record_each_tool_and_failures(self):
        post = lambda ev, **kw: W.request("POST", "/api/hook", {"hook_event_name": ev, "session_id": S_BUSY, "cwd": str(W.misc), **kw})
        post("UserPromptSubmit")
        post("PreToolUse", tool_name="Bash", tool_input={"command": "make"}, tool_use_id="a")
        post("PostToolUseFailure", tool_use_id="a", duration_ms=5000)
        post("PreToolUse", tool_name="Read", tool_input={"file_path": "/x/y.py"}, tool_use_id="b")
        steps = W.bots()[S_BUSY]["now"]["steps"]
        self.assertEqual([s["doing"] for s in steps], ["got a new message", "running make", "reading y.py"])
        self.assertEqual((steps[1]["ok"], steps[1]["ms"]), (False, 5000))
        self.assertNotIn("ok", steps[2])  # still running
        post("PreCompact", trigger="auto")
        now = W.bots()[S_BUSY]["now"]
        self.assertEqual((now["doing"], now["steps"][-1]["memory"]), ("summing up its memory", True))

    def test_activity_counts_replies_per_project_and_day(self):
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(W.session_path(S_PHYS, W.physics), "a") as f:
            for _ in range(3):
                f.write(json.dumps({"type": "assistant", "timestamp": stamp, "cwd": str(W.physics), "message": {
                    "role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "x"}],
                    "usage": {"input_tokens": 1, "output_tokens": 100}}}) + "\n")
        res = W.get("/api/bots")[1]
        today = res["activity"]["physics"][-1]
        self.assertEqual((today["replies"], today["tokens"], today["bots"]), (3, 300, 1))
        self.assertEqual(len(res["activity"]["physics"]), 14)
        self.assertNotIn("days", res["bots"][0])


class FileChanges(Base):
    def setUp(self):
        super().setUp()
        self.target = W.physics / "notes.md"
        self.target.write_text("line one\nline TWO\nline three\n")
        hist = W.home / ".claude" / "file-history" / S_PHYS
        hist.mkdir(parents=True, exist_ok=True)
        (hist / "aa11@v1").write_text("line one\nline two\n")
        with open(W.session_path(S_PHYS, W.physics), "a") as f:
            f.write(json.dumps({"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": {
                "notes.md": {"backupFileName": "aa11@v1", "version": 1, "backupTime": "2026-12-14T10:00:00Z"},
                "made.md": {"backupFileName": None, "version": 1, "backupTime": "2026-12-14T10:00:00Z"}}}}) + "\n")
            f.write(json.dumps({"type": "assistant", "cwd": str(W.physics), "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": str(self.target)}},
                {"type": "tool_use", "name": "Write", "input": {"file_path": str(W.physics / "made.md")}}]}}) + "\n")
        (W.physics / "made.md").write_text("brand new\n")
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in (self.target, W.physics / "made.md")])

    def change(self, path):
        return W.get(f"/api/change?id={S_PHYS}&path={path}")

    def test_knows_says_which_changes_can_be_shown(self):
        rows = {r["path"]: r.get("before") for r in W.get("/api/knows?id=" + S_PHYS)[1]["changed"]}
        self.assertEqual(rows[str(self.target)], "saved")
        self.assertEqual(rows[str(W.physics / "made.md")], "new")

    def test_shows_the_lines_it_changed(self):
        code, d = self.change(self.target)
        self.assertEqual(code, 200, d)
        self.assertEqual((d["added"], d["removed"], d["made"]), (2, 1, False))
        self.assertIn("+line TWO", d["diff"])
        self.assertIn("-line two", d["diff"])
        self.assertTrue(self.change(W.physics / "made.md")[1]["made"])
        self.assertEqual(self.change("/etc/passwd")[0], 404)  # only files this bot changed

    def test_put_back_keeps_the_current_version(self):
        d = self.change(self.target)[1]
        self.fails("undo-file", {"sessionId": S_PHYS, "path": str(self.target), "expect": "stale"}, "changed since")
        out = self.ok("undo-file", {"sessionId": S_PHYS, "path": str(self.target), "expect": d["now"]})
        self.assertIn("back as it was", out)
        self.assertEqual(self.target.read_text(), "line one\nline two\n")
        kept = list((W.blip_home / "undo").glob("*notes.md"))
        self.assertEqual(kept[-1].read_text(), "line one\nline TWO\nline three\n")
        self.fails("undo-file", {"sessionId": S_PHYS, "path": str(W.physics / "made.md"),
                                 "expect": self.change(W.physics / "made.md")[1]["now"]}, "made this file")

    def test_not_while_it_works(self):
        d = self.change(self.target)[1]
        self.fails("undo-file", {"sessionId": S_BUSY, "path": str(self.target), "expect": d["now"]}, "still working")
