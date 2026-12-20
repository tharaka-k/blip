"""A fake world for testing Blip: a temporary home folder with sample sessions, a fake `claude`,
and fake terminal / file opener / browser commands. Nothing real is read, changed or opened.

    python3 tests/world.py          runs a test server on http://localhost:8799 until Ctrl+C
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SERVER = TESTS.parent / "server.py"

# Session ids (the server only accepts hex and dashes).
S_PHYS = "11111111-1111-4111-8111-111111111111"   # sleeping, in the physics project, custom title
S_SUB = "22222222-2222-4222-8222-222222222222"    # open in a terminal and busy, nested project
S_WAIT = "33333333-3333-4333-8333-333333333333"   # background, waiting for the user
S_NIGHT = "44444444-4444-4444-8444-444444444444"  # background and done, no transcript file
S_BUSY = "55555555-5555-4555-8555-555555555555"   # background and working
S_XSS = "66666666-6666-4666-8666-666666666666"    # title with HTML in it
S_MASTER = "77777777-7777-4777-8777-777777777777"  # an old master-bot session: must stay hidden


def _line(kind, cwd, text, **extra):
    content = text if kind == "user" else [{"type": "text", "text": text}]
    return {"type": kind, "cwd": cwd, "timestamp": "2026-12-14T10:00:00Z",
            "message": {"role": kind, "content": content}, **extra}


class World:
    def __init__(self, port=8799):
        self.port = port
        self.root = Path(tempfile.mkdtemp(prefix="blip-test-"))
        self.home = self.root / "home"
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.blip_home = self.home / ".config" / "blip"
        for d in (self.home, self.state, self.bin, self.blip_home):
            d.mkdir(parents=True)
        for tool in ("gnome-terminal", "xdg-open", "browser", "gdbus"):
            (self.bin / tool).symlink_to(TESTS / "fake_tool.py")
        self.physics = self.home / "work" / "physics"
        self.sub = self.physics / "sub"
        self.misc = self.home / "misc"
        for d in (self.sub, self.misc):
            d.mkdir(parents=True)
        self.proc = None
        self.reset()

    # ----- data -----
    def session_path(self, sid, cwd):
        folder = self.home / ".claude" / "projects" / str(cwd).replace("/", "-")
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{sid}.jsonl"

    def write_session(self, sid, cwd, lines):
        with open(self.session_path(sid, cwd), "w") as f:
            for l in lines:
                f.write(json.dumps(l) + "\n")

    def reset(self):
        """Put sessions, settings and the fake claude's state back to the starting point."""
        shutil.rmtree(self.home / ".claude", ignore_errors=True)
        p, s, m = str(self.physics), str(self.sub), str(self.misc)
        self.write_session(S_PHYS, p, [
            _line("user", p, "<command-name>/clear</command-name>"),       # noise: skipped
            _line("user", p, "Write ten MCQs about waves\nwith traps"),
            _line("assistant", p, "Here are ten questions."),
            _line("assistant", p, "Second part of the answer."),           # merged into the reply above
            _line("user", p, "sidechain stuff", isSidechain=True),          # subagent: skipped
            {"type": "ai-title", "aiTitle": "Waves MCQs"},
            {"type": "custom-title", "customTitle": "Physics paper"},       # wins over the AI title
        ])
        self.write_session(S_SUB, s, [_line("user", s, "Sub task"), {"type": "ai-title", "aiTitle": "Sub project bot"}])
        self.write_session(S_WAIT, m, [_line("user", m, "Fix the printer\nIt jams"), _line("assistant", m, "Shall I?")])
        self.write_session(S_BUSY, m, [_line("user", m, "Long job")])
        self.write_session(S_XSS, m, [_line("user", m, 'Title <img src=x onerror="window.__xss=1"> & "quotes"')])
        master = str(self.blip_home / "master")
        self.write_session(S_MASTER, master, [_line("user", master, "old master question")])
        (self.state / "state.json").unlink(missing_ok=True)
        self.set_state(agents=[
            {"sessionId": S_SUB, "kind": "interactive", "status": "busy", "pid": 4242, "cwd": s},
            {"sessionId": S_WAIT, "id": "bg-wait", "kind": "background", "status": "idle", "state": "waiting", "cwd": m},
            {"sessionId": S_NIGHT, "id": "bg-night", "kind": "background", "status": "idle", "state": "done",
             "name": "Night job", "cwd": m, "startedAt": 1765000000000},
            {"sessionId": S_BUSY, "id": "bg-busy", "kind": "background", "status": "busy", "cwd": m},
        ])
        (self.state / "tool_exit.json").unlink(missing_ok=True)
        self.set_config({"projects": [
            {"id": "physics", "name": "Physics", "icon": "⚛️", "color": "#5b8def", "folder": "~/work/physics",
             "about": "Physics papers", "links": [{"label": "Notes", "target": "~/work/physics/notes.txt"}],
             "uploadFolder": "inbox", "tasks": ["Make a paper"]},
            {"id": "sub", "name": "Sub", "icon": "📁", "color": "#22aa66", "folder": "~/work/physics/sub"},
        ], "sessions": {}, "bots": {}})
        self.clear_calls()

    def set_state(self, **kw):
        f = self.state / "state.json"
        st = json.loads(f.read_text()) if f.exists() else {}
        st.update(kw)
        f.write_text(json.dumps(st))

    def set_tool_exit(self, **codes):
        (self.state / "tool_exit.json").write_text(json.dumps({k.replace("_", "-"): v for k, v in codes.items()}))

    def set_config(self, cfg):
        (self.blip_home / "config.json").write_text(json.dumps(cfg))

    def config(self):
        return json.loads((self.blip_home / "config.json").read_text())

    def calls(self, tool=None):
        f = self.state / "calls.jsonl"
        out = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [c for c in out if tool is None or c["tool"] == tool]

    def actions(self):
        """Calls other than the polling `claude agents --json --all`."""
        return [c for c in self.calls() if c["argv"][:1] != ["agents"]]

    def clear_calls(self):
        (self.state / "calls.jsonl").write_text("")

    # ----- server -----
    def env(self):
        return {"HOME": str(self.home), "BLIP_HOME": str(self.blip_home), "BLIP_PORT": str(self.port),
                "BLIP_CLAUDE": str(TESTS / "fake_claude.py"), "FAKE_STATE_DIR": str(self.state),
                "PATH": f"{self.bin}:/usr/bin:/bin", "BROWSER": str(self.bin / "browser"),
                # Pretend blip was started from a terminal tab that has since been closed.
                "GNOME_TERMINAL_SCREEN": "/org/gnome/Terminal/screen/dead", "GNOME_TERMINAL_SERVICE": ":1.999",
                "DISPLAY": ":0", "PYTHONDONTWRITEBYTECODE": "1",
                "BLIP_FLOW_TICK": "0.2", "BLIP_FLOW_SETTLE": "0", "BLIP_KEY_TTL": "0", "BLIP_CONN_TTL": "0", "BLIP_PROC": str(self.root / "proc")}

    def start(self):
        self.proc = subprocess.Popen([sys.executable, str(SERVER)], env=self.env(), cwd=str(self.home),
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("test server did not start")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(5)
        shutil.rmtree(self.root, ignore_errors=True)

    # ----- HTTP -----
    def request(self, method, path, body=None, headers=None, raw=None):
        h = {"X-Blip": "1", "Content-Type": "application/json"} if method == "POST" else {}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null") if "json" in r.headers.get("Content-Type", "") else r.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, action, body=None, **kw):
        return self.request("POST", "/api/" + action, body if body is not None else {}, **kw)

    def bots(self):
        return {b["sessionId"]: b for b in self.get("/api/bots")[1]["bots"]}


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))  # so `kill` also stops the test server
    w = World(int(sys.argv[1]) if len(sys.argv) > 1 else 8799).start()
    print(f"Test Blip on http://localhost:{w.port}  (fake home {w.home})  Ctrl+C to stop", flush=True)
    try:
        w.proc.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        w.stop()
