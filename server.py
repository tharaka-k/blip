#!/usr/bin/env python3
"""Blip: a local web dashboard for Claude Code. It shows your sessions as little bots, grouped by project.

Run:   python3 server.py            then open http://localhost:8787
       python3 server.py --open     also opens the browser
Only listens on 127.0.0.1. Uses only the Python standard library (3.9+).

Settings live in ~/.config/blip/config.json (or $BLIP_HOME/config.json).
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import sys
import time
import uuid
import webbrowser
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

PORT = int(os.environ.get("BLIP_PORT", "8787"))
HOME = Path.home()
SESSIONS_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude")) / "projects"
HERE = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("BLIP_HOME", HOME / ".config" / "blip"))
CONFIG_FILE = CONFIG_DIR / "config.json"
CLAUDE = os.environ.get("BLIP_CLAUDE") or shutil.which("claude") or str(HOME / ".local" / "bin" / "claude")
IS_MAC, IS_WIN = sys.platform == "darwin", os.name == "nt"
PROC = Path(os.environ.get("BLIP_PROC", "/proc"))  # tests point this at a fake /proc

MASTER_DIR = CONFIG_DIR / "master"  # where the master bot (the white one) runs
LEADS_DIR = CONFIG_DIR / "leads"    # where each project's lead bot runs: leads/<project id>
_sending = set()  # bots a reply is being delivered to right now
_sending_lock = threading.Lock()


# ---------- settings ----------
def load_config():
    if not CONFIG_FILE.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text("{}")
    try:
        cfg = json.loads(CONFIG_FILE.read_text() or "{}")
    except ValueError:
        cfg = {}
    for key, default in (("projects", []), ("sessions", {}), ("bots", {})):
        cfg.setdefault(key, default)
    return cfg


_config_lock = threading.RLock()  # settings are read, changed and saved by one request at a time


def save_config(cfg):
    tmp = CONFIG_FILE.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    tmp.replace(CONFIG_FILE)


def resolve(folder):
    return str(Path(os.path.expanduser(folder or "~")).resolve())


def projects_view(cfg):
    out = []
    for p in cfg["projects"]:
        q = dict(p)
        q["path"] = resolve(p.get("folder"))
        q["hasClaudeMd"] = (Path(q["path"]) / "CLAUDE.md").exists()
        out.append(q)
    return out


def project_of(bot, cfg, projects):
    pid = cfg["sessions"].get(bot["sessionId"])
    if pid == "other" or any(p["id"] == pid for p in projects):
        return pid
    cwd, best = bot.get("cwd") or "", None
    for p in projects:
        if cwd == p["path"] or cwd.startswith(p["path"] + os.sep):
            if not best or len(p["path"]) > len(best["path"]):
                best = p
    return best["id"] if best else "other"


# ---------- reading saved sessions ----------
def _text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or []
                     if isinstance(b, dict) and b.get("type") == "text" and b.get("text"))


def _is_noise(text):
    t = text.strip()
    return (not t) or t.startswith("<") or t.startswith("Caveat:")


class SessionFile:
    """Reads one Claude Code transcript (.jsonl) incrementally: only new lines are parsed on each call."""
    KEEP = 200  # messages kept in memory for the chat panel

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self._reset()

    def _reset(self):
        self.offset, self.ino, self.partial, self.head = 0, None, b"", b""
        self.titles, self.cwd, self.first_user, self.last_user, self.last_reply = {}, None, None, None, None
        self.turns, self.msgs, self.mtime = 0, [], 0
        self.ctx, self.model = 0, ""
        self.asks = {}  # AskUserQuestion tool_use id -> the ask dict in msgs (to mark it answered)
        self.last_plan = None
        self.plans = {}  # plan file -> its text as last written (ExitPlanMode's own copy can be an older one)
        self.days = {}  # local date -> [replies, output tokens], for the activity strip

    def refresh(self):
        with self.lock:
            st = self.path.stat()
            if st.st_ino == self.ino and st.st_size == self.offset and st.st_mtime == self.mtime:
                return self
            with open(self.path, "rb") as f:
                # New, shorter or rewritten file (its first line changed): start again.
                if st.st_ino != self.ino or st.st_size < self.offset or f.read(len(self.head)) != self.head:
                    self._reset()
                    self.ino = st.st_ino
                self.mtime = st.st_mtime
                if st.st_size == self.offset:
                    return self
                if not self.head:
                    f.seek(0)
                    self.head = f.read(256)
                f.seek(self.offset)
                data = self.partial + f.read(st.st_size - self.offset)
                self.offset = st.st_size
            lines = data.split(b"\n")
            self.partial = lines.pop()  # an unfinished last line is kept for next time
            for raw in lines:
                self._line(raw)
            return self

    def _line(self, raw):
        if not raw.strip():
            return
        try:
            d = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            return
        t = d.get("type")
        if t == "custom-title":
            self.titles["custom"] = d.get("customTitle")
        elif t == "agent-name":
            self.titles["agent"] = d.get("agentName")
        elif t == "ai-title":
            self.titles["ai"] = d.get("aiTitle")
        elif t == "summary":
            self.titles.setdefault("summary", d.get("summary"))
        elif t == "system" and d.get("subtype") == "local_command" and not d.get("isSidechain"):
            self._command(str(d.get("content") or ""), d.get("timestamp"))
        elif t in ("user", "assistant") and not d.get("isSidechain"):
            self.cwd = self.cwd or d.get("cwd")
            m = d.get("message") or {}
            if t == "assistant" and isinstance(m.get("usage"), dict) and m.get("model") != "<synthetic>":
                u = m["usage"]  # what the model saw on this turn: how full its memory window is
                self.ctx = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                self.model = str(m.get("model") or self.model)
                day = local_day(d.get("timestamp"))
                if day:
                    cell = self.days.setdefault(day, [0, 0])
                    cell[0] += 1
                    cell[1] += int(u.get("output_tokens") or 0)
            self._asks(t, m.get("content"), d.get("timestamp"))
            text = _text_of(m.get("content"))
            if _is_noise(text) or (m.get("model") == "<synthetic>" and text.strip() == "No response requested."):
                return
            if t == "user":
                for a in self.asks.values():  # a message after a question answers it (Blip's buttons send one)
                    a.setdefault("answer", re.sub(r"^My answer:\s*", "", text.strip())[:300])
            if t == "user":
                self.turns += 1
                self.first_user = self.first_user or text
                self.last_user = text
            else:
                self.last_reply = text
            if self.msgs and self.msgs[-1]["role"] == t == "assistant":
                self.msgs[-1]["text"] += ("\n\n" if self.msgs[-1]["text"] else "") + text
            else:
                self.msgs.append({"role": t, "text": text, "time": d.get("timestamp")})
                if len(self.msgs) > self.KEEP:
                    del self.msgs[:-self.KEEP]

    def _command(self, content, stamp):
        """A slash command typed to the bot (/mcp, /model ...) and the CLI's own answer to it."""
        name = re.search(r"<command-name>(.*?)</command-name>", content, re.S)
        out = re.search(r"<local-command-(?:stdout|stderr)>(.*?)</local-command-(?:stdout|stderr)>", content, re.S)
        if name:
            args = re.search(r"<command-args>(.*?)</command-args>", content, re.S)
            text = (name.group(1).strip() + " " + (args.group(1).strip() if args else "")).strip()
            self.msgs.append({"role": "user", "text": text[:2000], "time": stamp})
        elif out and out.group(1).strip():
            text = re.sub(r"\x1b\[[0-9;]*m", "", out.group(1)).strip()  # no terminal colours
            self.msgs.append({"role": "cli", "text": text[:4000], "time": stamp})
        else:
            return
        if len(self.msgs) > self.KEEP:
            del self.msgs[:-self.KEEP]

    def _asks(self, t, content, stamp):
        """A question the bot asks with its question tool (options to pick), and its answer."""
        if not isinstance(content, list):
            return
        for c in content:
            if not isinstance(c, dict):
                continue
            if t == "assistant" and c.get("type") == "tool_use" and c.get("name") == "AskUserQuestion":
                qs = []
                for q in ((c.get("input") or {}).get("questions") or [])[:4]:
                    if isinstance(q, dict) and q.get("question"):
                        qs.append({"question": str(q["question"])[:600], "header": str(q.get("header") or "")[:40],
                                   "multi": bool(q.get("multiSelect")),
                                   "options": [{"label": str(o.get("label") or "")[:120], "description": str(o.get("description") or "")[:300]}
                                               for o in (q.get("options") or [])[:6] if isinstance(o, dict) and o.get("label")]})
                if not qs:
                    continue
                ask = {"id": str(c.get("id") or ""), "questions": qs}
                self.asks[ask["id"]] = ask
                if self.msgs and self.msgs[-1]["role"] == "assistant":
                    self.msgs[-1].setdefault("asks", []).append(ask)
                else:
                    self.msgs.append({"role": "assistant", "text": "", "time": stamp, "asks": [ask]})
            elif t == "assistant" and c.get("type") == "tool_use" and c.get("name") in ("Write", "Edit") and \
                    "/.claude/plans/" in str((c.get("input") or {}).get("file_path") or ""):
                inp = c["input"]
                self.last_plan = inp["file_path"]
                if c["name"] == "Write":
                    self.plans[inp["file_path"]] = str(inp.get("content") or "")
                elif inp["file_path"] in self.plans:
                    self.plans[inp["file_path"]] = self.plans[inp["file_path"]].replace(str(inp.get("old_string") or ""), str(inp.get("new_string") or ""), 1)
            elif t == "assistant" and c.get("type") == "tool_use" and c.get("name") == "ExitPlanMode":
                inp = c.get("input") or {}
                # newer CLIs send it empty: then the plan is the newest plan file this session wrote
                plan = self.plans.get(str(inp.get("planFilePath") or "")) or inp.get("plan") or self.plans.get(self.last_plan) or ""
                ask = {"id": str(c.get("id") or ""), "plan": str(plan)[:8000]}
                self.asks[ask["id"]] = ask
                if self.msgs and self.msgs[-1]["role"] == "assistant":
                    self.msgs[-1].setdefault("asks", []).append(ask)
                else:
                    self.msgs.append({"role": "assistant", "text": "", "time": stamp, "asks": [ask]})
            elif t == "user" and c.get("type") == "tool_result" and c.get("tool_use_id") in self.asks:
                r = c.get("content")
                r = r if isinstance(r, str) else _text_of(r)
                if not c.get("is_error"):  # interrupted or refused: the next message says what happened
                    self.asks[c["tool_use_id"]]["answer"] = str(r)[:600]

    def summary(self):
        if not self.first_user:
            return None
        title = (self.titles.get("custom") or self.titles.get("agent") or self.titles.get("ai")
                 or self.titles.get("summary") or self.first_user.splitlines()[0])
        return {"sessionId": self.path.stem, "title": title.strip()[:80], "cwd": self.cwd or "",
                "updated": int(self.mtime * 1000), "turns": self.turns,
                "lastPrompt": (self.last_user or "")[:300], "lastReply": (self.last_reply or "")[:400],
                "model": self.model, "ctx": self.ctx, "window": context_window(self.model, self.ctx),
                "days": {k: v[:] for k, v in self.days.items() if k >= ACTIVITY_FROM()}}


ACTIVITY_DAYS = 14
ACTIVITY_FROM = lambda: (date.today() - timedelta(days=ACTIVITY_DAYS - 1)).isoformat()


def local_day(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return None


def activity(bots):
    """Per project, the last two weeks day by day: replies, output tokens and how many bots worked."""
    days = [(date.today() - timedelta(days=i)).isoformat() for i in range(ACTIVITY_DAYS - 1, -1, -1)]
    out = {}
    for b in bots:
        mine = b.pop("days", None) or {}
        row = out.setdefault(b["project"], [{"day": d, "replies": 0, "tokens": 0, "bots": 0} for d in days])
        for cell in row:
            if cell["day"] in mine:
                r, t = mine[cell["day"]]
                cell["replies"] += r
                cell["tokens"] += t
                cell["bots"] += 1
    return out


def context_window(model, used=0):
    """Tokens a model can hold at once: 1M for the long-context variants ("[1m]"), else 200k."""
    return 1_000_000 if "[1m]" in (model or "") or used > 200_000 else 200_000


_files = {}  # transcript path -> SessionFile


def session_file(path):
    sf = _files.get(path)
    if sf is None:
        sf = _files[path] = SessionFile(path)
    return sf.refresh()


def summarize(path: Path):
    return session_file(path).summary()


def live_sessions():
    try:
        out = subprocess.run([CLAUDE, "agents", "--json", "--all"], cwd=HOME,
                             capture_output=True, text=True, timeout=15).stdout
        return {s["sessionId"]: s for s in json.loads(out or "[]") if s.get("sessionId")}
    except Exception:
        return {}


def state_of(live):
    if not live:
        return "sleeping"
    status = (live.get("status") or "").lower()
    if status == "busy":
        return "working"
    state = (live.get("state") or "").lower()
    if status in ("waiting", "needs_input", "blocked") or state in ("waiting", "needs_input", "blocked"):
        return "needs-you"
    if live.get("kind") == "background" and state == "done":
        return "done"
    return "awake"


def all_bots(cfg=None):
    cfg = cfg or load_config()
    projects = projects_view(cfg)
    live = live_sessions()
    catalog = key_catalog(cfg)
    bots = {}
    if SESSIONS_DIR.exists():
        for f in SESSIONS_DIR.glob("*/*.jsonl"):
            try:
                s = summarize(f)
            except OSError:
                continue
            if s and not is_master(s.get("cwd")):
                bots[s["sessionId"]] = dict(s)
    for sid, l in live.items():
        if is_master(l.get("cwd")):
            continue
        b = bots.setdefault(sid, {"sessionId": sid, "title": l.get("name") or sid[:8], "cwd": l.get("cwd", ""),
                                  "updated": l.get("startedAt", 0), "turns": 0, "lastPrompt": "", "lastReply": ""})
        if l.get("name"):
            b["title"] = l["name"]
        b["live"] = {k: l.get(k) for k in ("id", "kind", "status", "state", "pid")}
    for b in bots.values():
        b["state"] = state_of(b.get("live"))
        b["project"] = project_of(b, cfg, projects)
        b["botName"] = (cfg["bots"].get(b["sessionId"]) or {}).get("name")
        tpl = universal_of(b["sessionId"], cfg)
        if tpl:
            b["from"] = tpl["id"]
        proj = next((p for p in projects if p["id"] == b["project"]), None)
        eff = effective_keys(own_keys(b["sessionId"], cfg), tpl, proj, catalog)
        b["keys"] = {k: v for k, v in eff.items() if v != "off"}
        b["keyOwn"] = own_keys(b["sessionId"], cfg)
        b["keyUntil"] = key_until(b["sessionId"], cfg)
    apply_live(bots, live)
    for wf in cfg.get("workflows") or []:  # bots in a workflow carry its name and their role
        for n in wf.get("nodes") or []:
            if n.get("sid") in bots:
                bots[n["sid"]]["flow"] = {"id": wf["id"], "name": wf["name"], "role": n["role"]}
    return sorted(bots.values(), key=lambda b: b["updated"], reverse=True), projects


def suggestions(cfg):
    """Folders where the user already ran Claude, that no project covers yet."""
    bots, projects = all_bots(cfg)
    counts, last = {}, {}
    for b in bots:
        if b["project"] != "other" or not b["cwd"]:
            continue
        counts[b["cwd"]] = counts.get(b["cwd"], 0) + 1
        last[b["cwd"]] = max(last.get(b["cwd"], 0), b["updated"])
    return [{"path": p, "folder": shorten(p), "name": Path(p).name.replace("-", " ").replace("_", " ").title() or "Home",
             "sessions": n, "updated": last[p], "isHome": p == str(HOME)}
            for p, n in sorted(counts.items(), key=lambda kv: -kv[1]) if Path(p).is_dir()]


def shorten(p):
    h = str(HOME)
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


def transcript(sid, limit=60):
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid or ""):
        return [], 0
    files = list(SESSIONS_DIR.glob(f"*/{sid}.jsonl"))
    if not files:
        return [], 0
    sf = session_file(files[0])
    return sf.msgs[-limit:], sf.offset


# ---------- context: what the bots of a project read, may reach, and remember ----------
# Claude Code (not Blip) loads CLAUDE.md files and the project's auto memory into every session, and
# enforces the permissions in its settings files. Blip shows them, and changes them only when asked.
def git_root(path):
    p = Path(path)
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def read_json(f):
    try:
        d = json.loads(Path(f).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def user_settings():
    return read_json(CLAUDE_HOME / "settings.json")


def memory_dir(path):
    """Claude Code keeps one auto-memory folder per git repository (or folder, outside git)."""
    custom = user_settings().get("autoMemoryDirectory")
    if isinstance(custom, str) and custom.strip():
        return Path(os.path.expanduser(custom.strip()))
    root = git_root(path) or Path(path)
    return SESSIONS_DIR / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / "memory"


def memory_enabled(path):
    if os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1":
        return False
    root = git_root(path) or Path(path)
    for f in (CLAUDE_HOME / "settings.json", root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"):
        if read_json(f).get("autoMemoryEnabled") is False:
            return False
    return True


def lines_of(f):
    try:
        return f.read_text(errors="replace").count("\n") + 1
    except OSError:
        return 0


def frontmatter(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        k, _, v = line.partition(":")
        if v and not line.startswith(" "):
            out[k.strip()] = v.strip()
    return out


def note_files(path):
    """Instruction files every bot started in `path` loads, in order, plus those that load later."""
    path = Path(path)
    out = []
    def add(f, kind, when="start"):
        if f.is_file():
            out.append({"path": str(f), "kind": kind, "when": when, "lines": lines_of(f), "size": f.stat().st_size})
    add(CLAUDE_HOME / "CLAUDE.md", "global")
    for f in sorted((CLAUDE_HOME / "rules").glob("*.md")):
        add(f, "global")
    for d in reversed(list(path.parents)[:-1]):  # folders above the project, top first (not the filesystem root)
        add(d / "CLAUDE.md", "above"); add(d / "CLAUDE.local.md", "above")
    add(path / "CLAUDE.md", "project"); add(path / ".claude" / "CLAUDE.md", "project"); add(path / "CLAUDE.local.md", "local")
    for f in sorted((path / ".claude" / "rules").glob("*.md")):
        add(f, "rule", "start" if "paths" not in frontmatter(f.read_text(errors="replace")) else "later")
    # CLAUDE.md files in subfolders load once a bot works in that folder: look 3 levels deep, at most 20
    found, base = [], len(path.parts)
    for d, dirs, names in os.walk(path):
        depth = len(Path(d).parts) - base
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in ("node_modules", "venv", "__pycache__")) if depth < 3 else []
        if depth and "CLAUDE.md" in names:
            found.append(Path(d) / "CLAUDE.md")
        if len(found) >= 20:
            break
    for f in found:
        add(f, "folder", "later")
    return out


def memory_view(path):
    d = memory_dir(path)
    files = []
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        text = f.read_text(errors="replace")
        meta = frontmatter(text)
        files.append({"name": f.name, "path": str(f), "lines": lines_of(f), "index": f.name == "MEMORY.md",
                      "title": meta.get("name") or f.stem, "description": meta.get("description", "")})
    return {"dir": str(d), "enabled": memory_enabled(path), "files": files}


def settings_files(path):
    root = git_root(path) or Path(path)
    return [("you", CLAUDE_HOME / "settings.json"), ("project", root / ".claude" / "settings.json"),
            ("local", root / ".claude" / "settings.local.json")]


def reach_view(path):
    """Where the project's bots can go: its folder, extra folders, blocked paths and saved approvals."""
    out = {"folder": str(path), "file": str(settings_files(path)[2][1]), "dirs": [], "deny": [], "allow": []}
    for src, f in settings_files(path):
        perms = read_json(f).get("permissions") or {}
        for key, field in (("dirs", "additionalDirectories"), ("deny", "deny"), ("allow", "allow")):
            for v in perms.get(field) or []:
                if isinstance(v, str):
                    out[key].append({"value": v, "source": src})
    return out


def context_view(pid):
    cfg = load_config()
    p = next((q for q in projects_view(cfg) if q["id"] == pid), None)
    if not p:
        raise ValueError("Unknown project")
    path = Path(p["path"])
    return {"notes": note_files(path), "memory": memory_view(path), "reach": reach_view(path),
            "links": p.get("links") or [], "path": str(path)}


def memory_folder(dir_):
    """A Claude Code auto-memory folder: ~/.claude/projects/<name>/memory, or the custom autoMemoryDirectory."""
    d = Path(os.path.expanduser(str(dir_ or ""))).resolve()
    custom = user_settings().get("autoMemoryDirectory")
    ok = (d.name == "memory" and d.parent.parent == SESSIONS_DIR.resolve()) or \
         (isinstance(custom, str) and custom.strip() and d == Path(os.path.expanduser(custom.strip())).resolve())
    if not ok:
        raise ValueError("Not a memory folder")
    return d


def memory_notes(dir_):
    d = memory_folder(dir_)
    files = []
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        if f.name == "MEMORY.md":
            continue
        text = f.read_text(errors="replace")
        meta = frontmatter(text)
        body = re.sub(r"^---\n.*?\n---\n", "", text, flags=re.S).strip()
        files.append({"name": f.name, "title": meta.get("name") or f.stem, "description": meta.get("description", ""),
                      "type": (meta.get("type") or ""), "text": body[:20000]})
    return {"dir": str(d), "files": files}


def context_file(pid, target):
    """The text of one note or memory file of a project: only files context_view lists."""
    view = context_view(pid)
    allowed = {n["path"] for n in view["notes"]} | {m["path"] for m in view["memory"]["files"]}
    if target not in allowed:
        raise ValueError("Not a context file of this project")
    return Path(target).read_text(errors="replace")[:200000]


# ---------- universal bots: defined once, copied into any project ----------
# A universal bot is like a class: a name, a one-line role, instructions, an optional first task and a
# model / mode. Starting one in a project makes a new bot (the object) in that project's folder, with
# the instructions added to its system prompt and the project's own details as its first message.
# Its instructions are added again with every message, so editing the universal bot changes all its copies.
# `claude --bg` names its new session only by a short id (the start of the session id), so the link
# from a bot to its universal bot is kept in config `made` as {short id: universal id}.
UNI_LIMITS = {"name": 30, "role": 120, "instructions": 8000, "task": 2000}


def universal_of(sid, cfg):
    made = cfg.get("made") or {}
    uid = next((u for short, u in made.items() if short and sid.startswith(short)), None)
    return next((t for t in cfg.get("universal") or [] if t["id"] == uid), None) if uid else None


def universal_prompt(tpl):
    return (f'You are "{tpl["name"]}", a universal bot the user defined in Blip and uses in several projects'
            + (f' ({tpl["role"]})' if tpl.get("role") else "") + ". Follow these instructions in every project:\n"
            + tpl["instructions"])


def bot_prompt(cwd, tpl=None):
    """Everything added to a bot's system prompt: its universal bot's instructions and its project's shared links."""
    parts = [universal_prompt(tpl)] if tpl and tpl.get("instructions") else []
    extra = shared_context(cwd)
    return "\n\n".join(parts + ([extra] if extra else []))


def universal_save(cfg, data):
    clean = {k: str(data.get(k) or "").strip()[:n] for k, n in UNI_LIMITS.items()}
    if not clean["name"]:
        raise ValueError("Give the universal bot a name")
    if not clean["instructions"]:
        raise ValueError("Write how it should work: its instructions")
    for k, allowed in (("mode", RUN_MODES), ("model", RUN_MODELS)):
        v = data.get(k) or ""
        if v and v not in allowed:
            raise ValueError("Unknown " + ("permission mode" if k == "mode" else "model"))
        clean[k] = v
    lst = cfg.setdefault("universal", [])
    existing = next((t for t in lst if t["id"] == data.get("id")), None) if data.get("id") else None
    if existing:
        existing.update(clean)
        return existing["id"]
    uid = slugify(clean["name"], {t["id"] for t in lst})
    lst.append({"id": uid, **clean, "created": int(time.time() * 1000)})
    return uid


def universal_view(cfg, bots):
    used = {}
    for b in bots:
        if b.get("from"):
            used.setdefault(b["from"], []).append(b["sessionId"])
    return [{**t, "bots": used.get(t["id"], [])} for t in cfg.get("universal") or []]


# ---------- keys: which bot may use Chrome, web lookups and each connection (MCP server) ----------
# A key is "off", "ask" (each use needs your OK) or "on". What a bot gets: its own choice, else its universal bot's,
# else KEY_DEFAULT (web on, everything else off); never more than its project allows (project `keys` are caps).
# Blip turns that into command-line flags every time it starts a bot, sends it a message, forks it or opens it in a
# terminal (`key_flags`). With Live on, a PreToolUse hook (`key_guard`) also refuses calls against keys someone set
# on purpose, for any session, including ones started outside Blip. Blip stores only names, never tokens.
KEY_LEVELS = ("off", "ask", "on")
KEY_DEFAULT = {"web": "on"}
KEY_SCAN = 40       # newest transcripts read to find connections only plugins or claude.ai know about
KEY_TTL = float(os.environ.get("BLIP_KEY_TTL", "60"))  # seconds the list of keys is kept
_key_cache = {"at": 0.0, "list": None}
KEY_ICONS = [("gmail", "✉️"), ("mail", "✉️"), ("calendar", "📅"), ("drive", "🗂️"), ("docs", "📄"), ("slack", "💬"),
             ("notion", "📝"), ("github", "🐙"), ("linear", "📐"), ("atlassian", "📋"), ("jira", "📋"),
             ("playwright", "🎭"), ("binance", "💰"), ("stripe", "💳"), ("cloudflare", "☁️"), ("datadog", "🐶"),
             ("postgres", "🗄️"), ("sql", "🗄️"), ("artifacts", "🖼️"), ("remote", "🛰️")]
CLAUDE_JSON = Path(os.environ.get("BLIP_CLAUDE_JSON", HOME / ".claude.json"))


def mcp_id(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(name))


def key_label(server):
    for pre, after in (("claude_ai_", ""), ("plugin_", "")):
        if server.startswith(pre):
            server = server[len(pre):]
            if pre == "plugin_" and "_" in server:  # plugin_<plugin>_<server>
                plugin, _, rest = server.partition("_")
                server = rest if rest and rest != plugin else plugin
    return server.replace("_", " ").replace("-", " ").strip() or server


def key_icon(server):
    low = server.lower()
    return next((i for k, i in KEY_ICONS if k in low), "🔌")


def key_of_tool(tool):
    tool = str(tool or "")
    if tool in ("WebFetch", "WebSearch"):
        return "web"
    if tool.startswith("mcp__claude-in-chrome__"):
        return "chrome"
    if tool.startswith("mcp__"):
        server = tool[5:].split("__", 1)[0]
        return "mcp:" + server if server else None
    return None


def _servers_in_transcripts():
    found = set()
    files = []
    if SESSIONS_DIR.exists():
        for f in SESSIONS_DIR.glob("*/*.jsonl"):
            try:
                files.append((f.stat().st_mtime, f))
            except OSError:
                pass
    for _, f in sorted(files, reverse=True)[:KEY_SCAN]:
        try:
            with open(f, errors="replace") as fh:
                for i, line in enumerate(fh):
                    if i > 120:
                        break
                    if "deferred_tools_delta" not in line and "mcp__" not in line:
                        continue
                    try:
                        a = (json.loads(line).get("attachment") or {})
                    except (ValueError, AttributeError):
                        continue
                    for n in a.get("addedNames") or [] if a.get("type") == "deferred_tools_delta" else []:
                        k = key_of_tool(n)
                        if k and k.startswith("mcp:"):
                            found.add(k[4:])
        except OSError:
            pass
    return found


def key_catalog(cfg=None):
    """Every key Blip can hand out: Chrome, web lookups, and each connection found in Claude Code's settings or
    in the tool lists of recent bots. Names only."""
    now = time.time()
    if _key_cache["list"] is not None and now - _key_cache["at"] < KEY_TTL:
        return _key_cache["list"]
    cfg = cfg or load_config()
    servers, where = {}, {}
    try:
        cj = json.loads(CLAUDE_JSON.read_text()) if CLAUDE_JSON.exists() else {}
    except (OSError, ValueError):
        cj = {}
    cj = cj if isinstance(cj, dict) else {}
    for name in (cj.get("mcpServers") or {}):
        servers.setdefault(mcp_id(name), "your settings")
    for path, pv in (cj.get("projects") or {}).items():
        for name in ((pv or {}).get("mcpServers") or {}) if isinstance(pv, dict) else {}:
            servers.setdefault(mcp_id(name), "local settings of " + shorten(path))
    for name in cj.get("claudeAiMcpEverConnected") or []:
        servers.setdefault(mcp_id(name), "claude.ai connector")
    for p in projects_view(cfg):
        try:
            mj = json.loads((Path(p["path"]) / ".mcp.json").read_text())
            for name in (mj.get("mcpServers") or {}):
                servers.setdefault(mcp_id(name), ".mcp.json of " + p["name"])
        except (OSError, ValueError, AttributeError):
            pass
    for name in _servers_in_transcripts():
        servers.setdefault(name, "plugin" if name.startswith("plugin_") else "seen in a bot")
    servers.pop("claude-in-chrome", None)
    out = [{"id": "chrome", "label": "Chrome", "icon": "🧭", "where": "your browser, signed in as you"},
           {"id": "web", "label": "Web lookups", "icon": "🔎", "where": "web search and fetching pages"}]
    out += sorted(({"id": "mcp:" + n, "label": key_label(n), "icon": key_icon(n), "where": w} for n, w in servers.items()),
                  key=lambda k: (k["where"] == "plugin", k["label"].lower()))
    _key_cache.update(at=now, list=out)
    return out


# Connections: what Claude Code can reach (claude.ai connectors, plugins, servers you added, Chrome), set up once for
# every bot; keys then decide which bots may use each one. Status comes from `claude mcp list` (it checks each one,
# which takes a while, so it is kept CONN_TTL s). Blip shows names, hosts and status only: never addresses' paths,
# commands' arguments or tokens.
CONN_TTL = float(os.environ.get("BLIP_CONN_TTL", "180"))
_conn_cache = {}  # folder -> (time, entries)
_conn_lock = threading.Lock()
CONN_STATUS = (("needs auth", "signin"), ("connected", "ok"), ("not configured", "unset"), ("failed", "failed"))
CHROME_HOSTS = [HOME / ".config" / b / "NativeMessagingHosts" / "com.anthropic.claude_code_browser_extension.json"
                for b in ("google-chrome", "chromium", "BraveSoftware/Brave-Browser", "microsoft-edge")] + \
               [HOME / "Library/Application Support" / b / "NativeMessagingHosts" / "com.anthropic.claude_code_browser_extension.json"
                for b in ("Google/Chrome", "Chromium", "BraveSoftware/Brave-Browser", "Microsoft Edge")]


def _mcp_list(folder, fresh=False):
    """`claude mcp list` run in a folder: [{name, target, status}] (servers of that folder included)."""
    key = str(folder)
    with _conn_lock:
        hit = _conn_cache.get(key)
        if hit and not fresh and time.time() - hit[0] < CONN_TTL:
            return hit[1]
    try:
        r = subprocess.run([CLAUDE, "mcp", "list"], cwd=folder, capture_output=True, text=True, timeout=120)
        lines = (r.stdout or "").splitlines()
    except (OSError, subprocess.TimeoutExpired):
        lines = []
    out = []
    for line in lines:
        name, sep, rest = line.strip().partition(": ")
        if not sep or " - " not in rest:
            continue
        target, _, status = rest.rpartition(" - ")
        status = re.sub(r"^\W+\s*", "", status).strip()
        out.append({"name": name.strip(), "target": target.strip(),
                    "status": next((v for k, v in CONN_STATUS if k in status.lower()), "other"), "said": status[:80]})
    with _conn_lock:
        _conn_cache[key] = (time.time(), out)
    return out


def _conn_where(target):
    """Only the kind and host of a server: never the path, query or command arguments (they can hold secrets)."""
    m = re.match(r"(https?)://([^/\s?#]+)", target)
    if m:
        return "web", m.group(2).rsplit("@", 1)[-1]
    word = target.split()[0] if target.split() else ""
    return "program", Path(word).name if word else ""


def _own_servers(cj, folder):
    """Servers you added, by scope: user (every project), local (one folder, only you), project (its .mcp.json)."""
    out = {}
    for n in (cj.get("mcpServers") or {}):
        out[n] = "user"
    if folder:
        pv = (cj.get("projects") or {}).get(str(folder)) or {}
        for n in (pv.get("mcpServers") or {}) if isinstance(pv, dict) else {}:
            out[n] = "local"
        try:
            for n in (json.loads((Path(folder) / ".mcp.json").read_text()).get("mcpServers") or {}):
                out.setdefault(n, "project")
        except (OSError, ValueError, AttributeError):
            pass
    return out


def connections_view(cfg, fresh=False):
    try:
        cj = json.loads(CLAUDE_JSON.read_text()) if CLAUDE_JSON.exists() else {}
    except (OSError, ValueError):
        cj = {}
    cj = cj if isinstance(cj, dict) else {}
    folders = {}  # projects that have servers of their own
    for p in projects_view(cfg):
        try:
            mine = {n: sc for n, sc in _own_servers(cj, Path(p["path"]).resolve()).items() if sc != "user"}
        except OSError:
            continue
        if mine and Path(p["path"]).is_dir():
            folders[p["id"]] = (p, mine)
    lists = {}
    jobs = [("", HOME)] + [(pid, p["path"]) for pid, (p, _) in folders.items()]
    threads = [threading.Thread(target=lambda k=k, f=f: lists.__setitem__(k, _mcp_list(f, fresh))) for k, f in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    user, home = _own_servers(cj, None), _own_servers(cj, HOME.resolve())
    out = []

    def add(e, scope, project=None):
        kind, host = _conn_where(e["target"])
        if e["name"].startswith("claude.ai "):
            scope, label, host = "account", e["name"][len("claude.ai "):], ""
        elif e["name"].startswith("plugin:"):
            parts = e["name"].split(":")
            scope, label, host = "plugin", parts[-1], ""
            e = {**e, "plugin": parts[1] if len(parts) > 2 else ""}
        else:
            label = e["name"]
        kid = "mcp:" + mcp_id(e["name"])
        out.append({"id": kid, "name": e["name"], "label": label, "icon": key_icon(mcp_id(e["name"])), "scope": scope,
                    "project": project, "kind": kind, "host": host, "status": e["status"], "said": e["said"], "plugin": e.get("plugin", "")})

    for e in lists.get("", []):
        if e["name"] not in home and any(e["name"] in mine for _, mine in folders.values()):
            continue  # one project's own: listed with that project below
        # set up elsewhere (managed settings, say): listed, but not removable here
        add(e, "home" if home.get(e["name"]) in ("local", "project") else "user" if e["name"] in home else "other")
    for pid, (p, mine) in folders.items():
        for e in lists.get(pid, []):
            if e["name"] in mine:
                add(e, mine[e["name"]], pid)
    chrome = any(h.exists() for h in CHROME_HOSTS)
    order = {"signin": 0, "failed": 1, "ok": 2, "other": 3, "unset": 4}
    out.sort(key=lambda c: (order.get(c["status"], 3), c["scope"] == "plugin", c["label"].lower()))
    return {"chrome": {"id": "chrome", "status": "ok" if chrome else "unset"}, "list": out,
            "checked": int(time.time() * 1000)}


CONN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}")


def conn_act(action, data, cfg):
    pid = str(data.get("project") or "")
    p = next((p for p in projects_view(cfg) if p["id"] == pid), None) if pid else None
    if pid and not p:
        raise ValueError("Unknown project")
    folder = safe_dir(p["path"]) if p else HOME
    name = str(data.get("name") or "").strip()
    if action == "conn-signin":  # signing in needs a browser and you: a terminal with the CLI's connections panel
        open_terminal(folder, ["/mcp"])
        return "Opened a terminal. Pick the connection in the list, sign in in your browser, then close that terminal."
    if not CONN_NAME.fullmatch(name):
        raise ValueError("Use a short name: letters, numbers, - _ or .")
    if action == "conn-add":
        url, command = str(data.get("url") or "").strip(), str(data.get("command") or "").strip()
        scope = "local" if p else "user"
        if url:
            if not re.fullmatch(r"https?://[^\s]+", url):
                raise ValueError("The address must start with https://")
            cmd = [CLAUDE, "mcp", "add", "--transport", "http", "-s", scope, name, url]
        elif command:
            try:
                words = shlex.split(command)
            except ValueError:
                raise ValueError("That command has an unclosed quote")
            cmd = [CLAUDE, "mcp", "add", "-s", scope, name, "--", *words]
        else:
            raise ValueError("Give its address (https://...) or the command that runs it")
        run(cmd, folder)
        msg = f"Added {name} for " + (f"{p['name']} only" if p else "every project")
    else:  # conn-remove: only servers you added; claude.ai connectors and plugins are managed where they come from
        try:
            cj = json.loads(CLAUDE_JSON.read_text()) if CLAUDE_JSON.exists() else {}
        except (OSError, ValueError):
            cj = {}
        scope = _own_servers(cj if isinstance(cj, dict) else {}, folder if p else None).get(name)
        if not scope or (p and scope == "user") or (not p and scope != "user"):
            raise ValueError(f"{name} isn't one you added here. claude.ai connectors are removed on claude.ai, plugins with /plugin.")
        run([CLAUDE, "mcp", "remove", "-s", scope, name], folder)
        msg = f"Removed {name}. Bots that are running keep it until they stop."
    with _conn_lock:
        _conn_cache.clear()
    _key_cache.update(list=None)
    return msg


def _rank(level):
    return KEY_LEVELS.index(level) if level in KEY_LEVELS else 0


KEY_MAX_FOR = 7 * 24 * 3600  # the longest a key can be given for, in seconds


def own_keys(sid, cfg):
    """A bot's own keys. Saved by full session id, or by the short id `claude --bg` printed when Blip started it.
    A key given for a while (config `keyUntil`) counts as taken away ("off") once its time is up."""
    bk = cfg.get("botKeys") or {}
    own = bk.get(sid) if sid in bk else next((v for k, v in bk.items() if k and sid and sid.startswith(k)), {})
    until = key_until(sid, cfg, live_only=False)
    if not until:
        return own
    now = time.time() * 1000
    return {**own, **{k: "off" for k, t in until.items() if t <= now and k in own}}


def key_until(sid, cfg, live_only=True):
    until = (cfg.get("keyUntil") or {}).get(sid) or {}
    now = time.time() * 1000
    return {k: t for k, t in until.items() if not live_only or t > now}


def key_note(eff, catalog):
    """Told to a bot with every message: the tools it has no key for, and how to ask for one."""
    off = [c["label"] for c in catalog if eff.get(c["id"]) == "off"]
    if not off:
        return ""
    return ("Blip, the user's dashboard, decides which tools you may use. You have no key for: " + ", ".join(off)
            + ". If your task needs one of these, don't get around it with other tools (no curl or scripts instead of web "
              "lookups) and don't ask with a question tool: end your reply with a line of its own like "
              "[[key Gmail | what you need it for]]. The user gives you the key with one click and tells you to go on.")


def join_prompt(*parts):
    return "\n\n".join(p for p in parts if p)


def project_by_cwd(cwd, cfg, sid=""):
    projects = projects_view(cfg)
    pid = project_of({"sessionId": sid, "cwd": str(cwd or "")}, cfg, projects)
    return next((p for p in projects if p["id"] == pid), None)


def effective_keys(own, tpl, project, catalog):
    out = {}
    for k in (c["id"] for c in catalog):
        grant = own.get(k) or ((tpl or {}).get("keys") or {}).get(k) or KEY_DEFAULT.get(k, "off")
        cap = ((project or {}).get("keys") or {}).get(k) or "on"
        out[k] = grant if _rank(grant) <= _rank(cap) else cap
    return out


def keys_for(sid, cwd, cfg, tpl=None, own=None):
    tpl = tpl if tpl is not None else universal_of(sid, cfg) if sid else None
    own = own if own is not None else own_keys(sid, cfg) if sid else {}
    return effective_keys(own, tpl, project_by_cwd(cwd, cfg, sid), key_catalog(cfg))


def _key_tools(k, level="on"):
    # Without the web key the usual shell downloaders are refused too, so a bot doesn't just use curl instead.
    # Giving the key never approves them, though. (A shell can still reach the network other ways: keys hold
    # well-behaved bots to your choice, they aren't a sandbox.)
    if k == "web":
        return ["WebFetch", "WebSearch", *(["Bash(curl:*)", "Bash(wget:*)"] if level == "off" else [])]
    return ["mcp__claude-in-chrome"] if k == "chrome" else ["mcp__" + k[4:]]


def key_flags(eff):
    """Command-line flags that give a bot exactly these keys."""
    deny, ask, allow = [], [], []
    for k, level in eff.items():
        (deny if level == "off" else ask if level == "ask" else allow).extend(_key_tools(k, level))
    flags = ["--chrome" if eff.get("chrome") in ("ask", "on") else "--no-chrome"]
    if deny:
        flags += ["--disallowedTools", ",".join(deny)]
    if allow:
        flags += ["--allowedTools", ",".join(allow)]
    if ask:
        flags += ["--settings", json.dumps({"permissions": {"ask": ask}})]
    return flags


def clean_keys(raw, catalog):
    ids = {c["id"] for c in catalog}
    out = {}
    for k, v in (raw or {}).items() if isinstance(raw, dict) else []:
        if k in ids and v in KEY_LEVELS:
            out[k] = v
    return out


def keys_save(cfg, data):
    """POST keys-save {scope: bot | project | universal, id, keys: {key: off|ask|on, or "" to inherit}}."""
    catalog = key_catalog(cfg)
    scope, rid = data.get("scope"), str(data.get("id") or "")
    raw = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    if scope == "bot":
        if not UUID_RE.fullmatch(rid):
            raise ValueError("Unknown bot")
        bk = cfg.setdefault("botKeys", {})
        cur = dict(own_keys(rid, cfg))
        for k in [k for k in bk if rid.startswith(k)]:  # one entry per bot, under its full id from now on
            bk.pop(k)
        target = cur
    elif scope == "project":
        p = next((p for p in cfg["projects"] if p["id"] == rid), None)
        if not p:
            raise ValueError("Unknown project")
        target = p.setdefault("keys", {})
    elif scope == "universal":
        t = next((t for t in cfg.get("universal") or [] if t["id"] == rid), None)
        if not t:
            raise ValueError("Unknown universal bot")
        target = t.setdefault("keys", {})
    else:
        raise ValueError("Unknown key scope")
    ids = {c["id"] for c in catalog}
    try:
        secs = min(int(data.get("for") or 0), KEY_MAX_FOR)
    except (TypeError, ValueError):
        raise ValueError("Unknown time for the key")
    until = cfg.setdefault("keyUntil", {}).setdefault(rid, {}) if scope == "bot" else {}
    for k, v in raw.items():
        if k not in ids:
            continue
        until.pop(k, None)
        if v in KEY_LEVELS:
            target[k] = v
            if secs > 0 and v != "off" and scope == "bot":
                until[k] = int(time.time() * 1000 + secs * 1000)
        elif not v:
            target.pop(k, None)
    if scope == "bot":
        if target:
            cfg["botKeys"][rid] = target
        if not until:
            cfg["keyUntil"].pop(rid, None)
    save_config(cfg)
    if scope == "bot" and secs > 0:
        return f"Key given for {secs // 3600} h. It counts from the bot's next message." if secs >= 3600 else \
            f"Key given for {max(1, secs // 60)} min. It counts from the bot's next message."
    return "Keys saved. They count from the bot's next message." if scope == "bot" else "Keys saved."


def key_guard(data):
    """The PreToolUse hook for web lookups and connections: refuse what a key set on purpose doesn't allow.
    Only keys someone chose (on the bot, its universal bot or its project) count here, so sessions you run
    yourself keep their usual tools unless you decided otherwise."""
    sid, tool = str(data.get("session_id") or ""), str(data.get("tool_name") or "")
    k = key_of_tool(tool)
    if not k or not UUID_RE.fullmatch(sid) or is_master(data.get("cwd")):
        return {}
    cfg = load_config()
    tpl = universal_of(sid, cfg)
    project = project_by_cwd(data.get("cwd"), cfg, sid)
    chosen = [v for v in (own_keys(sid, cfg).get(k), ((tpl or {}).get("keys") or {}).get(k),
                          ((project or {}).get("keys") or {}).get(k)) if v in KEY_LEVELS]
    if not chosen:
        return {}
    level = min(chosen, key=_rank)
    label = next((c["label"] for c in key_catalog(cfg) if c["id"] == k), k)
    if level == "off":
        with LIVE_COND:
            cur = LIVE.get(sid)
            if cur:  # the hooks already know it (Live on): show the refusal among its steps
                steps = cur.setdefault("steps", [])
                steps.append({"t": int(time.time() * 1000), "doing": f"no key for {label}", "ok": False, "id": "", "key": k})
                del steps[:-STEPS_KEPT]
                _bump()
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": f"This bot has no key for {label} in Blip. "
                                       "Don't try another way to reach it; tell the user it needs that key."}}
    if level == "ask":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                       "permissionDecisionReason": f"{label} needs your OK each time (Blip key)."}}
    return {}


def shared_context(cwd):
    """Text added to a bot's instructions: the links of its project that you share with bots."""
    cfg = load_config()
    best = None
    for p in projects_view(cfg):
        if str(cwd) == p["path"] or str(cwd).startswith(p["path"] + os.sep):
            if not best or len(p["path"]) > len(best["path"]):
                best = p
    links = [l for l in (best or {}).get("links") or [] if l.get("share")]
    if not links:
        return ""
    return (f'Context for the project "{best["name"]}", shared by the user through Blip. Use these when they help:\n'
            + "\n".join(f"- {l['label']}: {l['target']}" for l in links))


def knows(sid):
    """What one bot has in its head, from its conversation file: notes it loaded, files it read and changed."""
    files = list(SESSIONS_DIR.glob(f"*/{sid}.jsonl")) if UUID_RE.fullmatch(sid or "") else []
    if not files:
        raise ValueError("Session not found")
    loaded, read, changed, task, cwd, start, tokens, commands, web = {}, {}, {}, "", "", "", 0, 0, 0
    used = {}
    # What fills its memory window: the first call's size is what it starts with (Claude Code's instructions,
    # tools, notes); after that, each growth is put down to the steps whose results came in between.
    base, prev, msg_id, pending, parts, setup = None, 0, None, [], [], {}
    edits, worktree = {}, None  # tool_use id -> file it tried to change; its own git worktree, if it made one
    with open(files[0], errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            cwd = d.get("cwd") or cwd
            start = start or d.get("cwd") or ""
            a = d.get("attachment") or {}
            if d.get("type") == "attachment" and a.get("type") == "instructions":
                for f in a.get("files") or []:
                    if isinstance(f, dict) and f.get("path"):
                        loaded[f["path"]] = f.get("type") or ""
                        if base is None:
                            setup["notes"] = setup.get("notes", 0) + len(str(f.get("content") or "")) // 4
            if d.get("type") == "attachment" and base is None:  # what Claude Code adds at the start, roughly in tokens
                at = a.get("type")
                if at == "skill_listing":
                    setup["skills"] = len(str(a.get("content") or "")) // 4
                    setup["skillCount"] = a.get("skillCount") or 0
                elif at == "agent_listing_delta":
                    setup["helpers"] = len("\n".join(map(str, a.get("addedLines") or []))) // 4
                elif at == "mcp_instructions_delta":
                    setup["connections"] = len(json.dumps(a.get("addedBlocks") or "")) // 4
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                base, prev, pending, parts = None, 0, [], []  # summarised: it starts again from here
                continue
            if d.get("type") == "attachment" and a.get("type") == "environment":
                env = a.get("snapshot") or {}
                worktree = {"path": env.get("workingDirectory"), "branch": (worktree or {}).get("branch")} if env.get("isWorktree") else None
            m = d.get("message") or {}
            if d.get("type") == "user" and isinstance(m.get("content"), list):
                for c in m["content"]:
                    if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in edits:
                        f = edits.pop(c["tool_use_id"])
                        if c.get("is_error"):  # refused or failed: it didn't change the file
                            changed[f] -= 1
                            if changed[f] <= 0:
                                changed.pop(f)
                    if isinstance(c, dict) and c.get("type") == "tool_result" and "worktree" in str(c.get("content"))[:80].lower():
                        mb = re.search(r"on branch \W?([\w./-]+)", str(c.get("content")))
                        if mb and worktree is not None:
                            worktree["branch"] = mb.group(1).rstrip("”\".")
                        elif mb:
                            worktree = {"path": None, "branch": mb.group(1).rstrip("”\".")}
            if d.get("type") == "user" and not _is_noise(_text_of(m.get("content"))):
                pending.append("your message")
            if d.get("type") == "user" and not task:
                t = _text_of(m.get("content"))
                if t and not t.lstrip().startswith("<"):
                    task = t[:600]
            if d.get("type") != "assistant":
                continue
            u = m.get("usage") or {}
            if u and m.get("model") != "<synthetic>":
                tokens = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                if m.get("id") != msg_id:  # one reply is written as several lines with the same usage
                    msg_id = m.get("id")
                    if base is None:
                        base = tokens
                    elif tokens > prev and pending:
                        parts.append({"what": pending, "tokens": tokens - prev})
                    pending = []
                    prev = tokens
            for c in m.get("content") or []:
                if not isinstance(c, dict) or c.get("type") != "tool_use":
                    continue
                name, inp = c.get("name"), c.get("input") or {}
                k = key_of_tool(name)
                if k:
                    used[k] = used.get(k, 0) + 1
                target = inp.get("file_path") or inp.get("notebook_path") or (inp.get("path") if name in ("Glob", "Grep") else None)
                pending.append(step_label(name, inp))
                if name == "Bash":
                    commands += 1
                elif name in ("WebFetch", "WebSearch"):
                    web += 1
                elif target and name in ("Read", "Glob", "Grep"):
                    read[target] = read.get(target, 0) + 1
                elif target and name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                    changed[target] = changed.get(target, 0) + 1
                    if c.get("id"):
                        edits[c["id"]] = target
    root = cwd.rstrip("/")
    extra = [x["value"] for x in reach_view(root or "/")["dirs"]] if root else []
    def where(f):
        f = os.path.normpath(os.path.join(root, f)) if root else f
        if f"/{sid}/" in f and re.match(r"/tmp/claude-\d+/", f):  # its own scratch space and task output
            return "scratch"
        if f.startswith(str(CLAUDE_HOME / "plans") + os.sep):  # the plan file plan mode writes
            return "scratch"
        if root and (f == root or f.startswith(root + os.sep)):
            return "inside"
        if any(f == os.path.expanduser(x) or f.startswith(os.path.expanduser(x).rstrip("/") + os.sep) for x in extra):
            return "extra"
        return "outside"
    rows = lambda dct: sorted(({"path": k, "times": v, "where": where(k)} for k, v in dct.items()), key=lambda r: r["path"])[:300]
    saved = file_versions(sid)
    changed_rows = rows(changed)
    for r in changed_rows:  # can the page show what it changed? ("saved" = the version before it, "new" = it made the file)
        v = saved.get(os.path.normpath(os.path.join(root, r["path"])) if root else r["path"])
        if v:
            r["before"] = "new" if v["backup"] is None else "saved"
    return {"cwd": cwd, "start": start, "task": task, "loaded": [{"path": k, "type": v} for k, v in loaded.items()],
            "read": rows(read), "changed": changed_rows, "commands": commands, "web": web, "tokens": tokens,
            "keysUsed": used, "fill": memory_fill(base, parts, tokens, setup),
            "worktree": worktree if worktree and worktree.get("path") else None}


def step_label(name, inp):
    """A short name for one tool call, for the memory window's breakdown."""
    t = inp.get("file_path") or inp.get("notebook_path") or inp.get("url") or inp.get("query") or inp.get("pattern") or inp.get("command") or inp.get("description") or ""
    t = str(t).strip().splitlines()[0] if str(t).strip() else ""
    if inp.get("file_path") or inp.get("notebook_path"):
        t = os.path.basename(t)
    nice = name.split("__")[-1].replace("_", " ") if name.startswith("mcp__") else name
    return f"{nice} {t[:48]}".strip()


def memory_fill(base, parts, tokens, setup):
    """The biggest things in the memory window now: what it started with, the biggest steps, the rest."""
    if not base or not tokens:
        return None
    merged = {}
    for p in parts:
        names = list(dict.fromkeys(p["what"]))
        label = names[0] if len(names) == 1 else f"{names[0]} + {len(names) - 1} more"
        merged[label] = merged.get(label, 0) + p["tokens"]
    big = sorted(merged.items(), key=lambda kv: -kv[1])[:5]
    big = [{"what": k, "tokens": v} for k, v in big if v >= max(500, tokens // 50)]
    start = min(base, tokens)
    pieces = [(f"{setup.get('skillCount') or ''} skills it can use".strip(), setup.get("skills", 0)),
              ("Helper types it can start", setup.get("helpers", 0)),
              ("Connections' instructions", setup.get("connections", 0)),
              ("Notes (CLAUDE.md)", setup.get("notes", 0))]
    pieces = [{"what": w, "tokens": t} for w, t in pieces if t >= 200]
    own = start - sum(p["tokens"] for p in pieces)
    if own < 0:  # an estimate went over: leave the pieces out rather than show nonsense
        pieces, own = [], start
    return {"start": start, "setup": [{"what": "Claude Code's own instructions and tools", "tokens": own}] + pieces,
            "steps": big, "rest": max(0, tokens - start - sum(x["tokens"] for x in big))}


def file_versions(sid):
    """The copies Claude Code saved of each file before this bot first changed it (its file history).
    Path -> {"backup": name in file-history/<sid> or None if the file didn't exist yet, "time": when}."""
    files = list(SESSIONS_DIR.glob(f"*/{sid}.jsonl")) if UUID_RE.fullmatch(sid or "") else []
    out, cwd = {}, ""
    if not files:
        return out
    with open(files[0], errors="replace") as fh:
        for line in fh:
            if '"cwd"' in line and '"file-history-snapshot"' not in line:
                m = re.search(r'"cwd":\s*"((?:[^"\\]|\\.)*)"', line)
                if m:
                    cwd = json.loads('"' + m.group(1) + '"')
            if '"file-history-snapshot"' not in line:
                continue
            try:
                snap = (json.loads(line).get("snapshot") or {}).get("trackedFileBackups") or {}
            except ValueError:
                continue
            for p, v in snap.items():
                if not isinstance(v, dict):
                    continue
                full = os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd or "/", p))
                ver = v.get("version") or 0
                if full not in out or ver < out[full]["version"]:
                    out[full] = {"backup": v.get("backupFileName"), "time": v.get("backupTime") or "", "version": ver}
    return out


MAX_DIFF_FILE = 600_000


def _read_text(f):
    if f.stat().st_size > MAX_DIFF_FILE:
        raise ValueError("This file is too big to compare here.")
    data = f.read_bytes()
    if b"\0" in data[:8000]:
        raise ValueError("This isn't a text file, so there's nothing to compare line by line.")
    return data.decode("utf-8", errors="replace")


def file_change(sid, path):
    """What this bot changed in one file: the version from before it, the file now, and the lines between."""
    import difflib
    import hashlib
    v = file_versions(sid).get(os.path.normpath(path or ""))
    if not v:
        raise ValueError("Claude Code didn't keep a copy of this file from before, so Blip can't show the change.")
    target = Path(path)
    before = None
    if v["backup"]:
        backup = CLAUDE_HOME / "file-history" / sid / v["backup"]
        if not backup.is_file() or "/" in v["backup"]:
            raise ValueError("The saved copy from before is gone.")
        before = _read_text(backup)
    now = _read_text(target) if target.is_file() else None
    diff = list(difflib.unified_diff((before or "").splitlines(), (now or "").splitlines(), lineterm="", n=3))[2:]
    plus = sum(1 for l in diff if l.startswith("+"))
    minus = sum(1 for l in diff if l.startswith("-"))
    return {"path": str(target), "since": v["time"], "made": before is None, "gone": now is None,
            "diff": diff[:1500], "cut": len(diff) > 1500, "added": plus, "removed": minus,
            "same": before == now, "now": hashlib.sha256((now or "").encode()).hexdigest()}


def undo_file(sid, bot, path, expect):
    """Put a file back the way it was before this bot changed it. The current file is kept in Blip's undo folder."""
    if bot["state"] == "working":
        raise ValueError("It is still working. Wait until it is done (or stop it), then put the file back.")
    ch = file_change(sid, path)
    if ch["made"]:
        raise ValueError("This bot made this file; there was no earlier version. Delete it yourself if you don't want it.")
    if ch["now"] != expect:
        raise ValueError("The file changed since you looked. Look at the change again first.")
    if ch["same"]:
        return "It's already the same as before."
    target = Path(path)
    keep = CONFIG_DIR / "undo" / f"{time.strftime('%Y%m%d-%H%M%S')}-{sid[:8]}-{target.name}"
    keep.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, keep)
    backup = CLAUDE_HOME / "file-history" / sid / file_versions(sid)[os.path.normpath(path)]["backup"]
    tmp = target.with_name(f".{target.name}.blip-undo")
    shutil.copyfile(backup, tmp)
    if target.exists():
        shutil.copymode(target, tmp)
    os.replace(tmp, target)
    return f"Put {target.name} back as it was before. The version you had is kept in {shorten(str(keep))}."


def write_json(f, data):
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, f)


NOTE_HEADING = "## Notes from Blip"


def forget_memory(d, name):
    """Delete one memory note and its line in MEMORY.md (the index bots read at start)."""
    f = d / name
    if not re.fullmatch(r"[\w.-]+\.md", name) or name == "MEMORY.md" or not f.is_file():
        raise ValueError("Unknown memory note")
    f.unlink()
    index = d / "MEMORY.md"
    if index.exists():
        kept = [l for l in index.read_text().splitlines(keepends=True) if f"({name})" not in l]
        index.write_text("".join(kept))
    return f"Forgot {name}"


def context_act(action, data):
    if action == "memory-forget" and data.get("dir"):
        return forget_memory(memory_folder(data["dir"]), str(data.get("name") or ""))
    cfg = load_config()
    p = next((q for q in projects_view(cfg) if q["id"] == data.get("project")), None)
    if not p:
        raise ValueError("Unknown project")
    path = Path(p["path"])

    if action == "context-note":
        # "Teach every bot": a line added to the project's CLAUDE.md, which every new bot loads.
        text = " ".join(str(data.get("text") or "").split())[:500]
        if not text:
            raise ValueError("Write what every bot should know")
        f = path / "CLAUDE.md"
        old = f.read_text() if f.exists() else ""
        if NOTE_HEADING not in old:
            old = (old.rstrip("\n") + "\n\n" if old.strip() else "") + NOTE_HEADING + "\n"
        f.write_text(old.rstrip("\n") + "\n- " + text + "\n")
        return f"Added to {shorten(str(f))}. Every new bot here will read it."

    if action == "memory-forget":
        return forget_memory(memory_dir(path), str(data.get("name") or ""))

    if action == "reach-save":
        # Written to the project's local Claude settings: extra folders, Read rules that block paths, and
        # approvals you take back. Approvals are only ever removed here, never added.
        f = settings_files(path)[2][1]
        settings = read_json(f)
        perms = settings.setdefault("permissions", {})
        dirs = []
        for x in data.get("dirs") or []:
            x = str(x).strip()
            full = Path(os.path.expanduser(x))
            if x not in (perms.get("additionalDirectories") or []) and (not full.is_absolute() or not full.is_dir()):
                raise ValueError(f"Not a folder: {x}")
            dirs.append(x)
        deny = []
        for x in data.get("deny") or []:
            x = str(x).strip()
            if x not in (perms.get("deny") or []) and not re.fullmatch(r"(Read|Edit)\([^()\n]{1,300}\)", x):
                raise ValueError(f"Not a rule Blip writes: {x}")
            deny.append(x)
        now_allow = perms.get("allow") or []
        allow = [x for x in data.get("allow") or [] if x in now_allow]
        for key, val in (("additionalDirectories", dirs), ("deny", deny), ("allow", allow)):
            if val:
                perms[key] = list(dict.fromkeys(val))
            else:
                perms.pop(key, None)
        if not perms:
            settings.pop("permissions")
        write_json(f, settings)
        return f"Saved in {shorten(str(f))}. New bots follow it; running bots after they restart."
    raise ValueError("Unknown action")


# ---------- lead bots: Blip (the white master bot) and one lead per project ----------
# Every lead runs `claude -p` in its own folder with read-only tools and no MCP servers. A project's
# lead reads that project's bots; Blip reads every project and every lead. They can't change anything
# themselves: they suggest actions as [[tell ...]] / [[start ...]] / [[ask ...]] lines, and the page
# shows a button for each one, so you decide. "master" is Blip's key; a project's key is its id.
_leads = {}  # key -> {"busy", "error", "started"}
_leads_lock = threading.Lock()

ACTIONS_HELP = """To coordinate, suggest actions. Put each on its own line, exactly like this:
[[tell SESSION_ID | the message to send to that bot]]
[[start PROJECT_ID | the job for a new bot in that project]]
[[stop SESSION_ID | why it should stop]]   (only for background bots that are working or waiting)
{extra}The user sees a button for each line and decides. Only suggest an action when it helps. Never say an
action is done: it only happens when the user clicks its button. Never suggest trades, payments or
deleting things."""

MASTER_PROMPT = """You are Blip, the master bot of a dashboard for Claude Code. The user runs many Claude Code
sessions ("bots"), grouped by project. Each project has a lead bot that looks after that project's bots.
You coordinate the leads: you watch over everything, find things, and hand work to the right project.

Before answering, read bots.md in your folder: it is a fresh list of every project, its lead and its bots
(state, title, last message, folder, transcript file). For details, read a bot's transcript (.jsonl) or
files in the project folders with Read, Grep and Glob. You cannot run commands or edit files.

Answer short and plain. Name bots by their name and say which project they're in.

""" + ACTIONS_HELP.format(extra="""[[ask PROJECT_ID | a question or job for that project's lead bot]]   (when the project's lead should handle it)
""")

LEAD_PROMPT = """You are {name}, the lead bot of the project "{project}" (id {pid}) in Blip, a dashboard for Claude
Code. The user runs Claude Code sessions ("bots"); the ones in this project are your team. Blip, the white
master bot, coordinates all projects; you know this project best and look after its bots.
{about}
Before answering, read bots.md in your folder: it is a fresh list of this project's bots (state, title,
last message, folder, transcript file). For details, read a bot's transcript (.jsonl) or the files in the
project folder {folder} with Read, Grep and Glob. You cannot run commands or edit files.

Answer short and plain. Name bots by their name.

""" + ACTIONS_HELP.format(extra="") + """
Only start bots in this project: [[start {pid} | ...]]."""


def lead_dir(key):
    return MASTER_DIR if key == "master" else LEADS_DIR / key


def is_master(cwd):
    """True for the folders lead bots run in: their sessions are not shown as bots."""
    if not cwd:
        return False
    p = Path(resolve(cwd))
    return p == MASTER_DIR.resolve() or p.parent == LEADS_DIR.resolve()


def lead_conf(cfg, key):
    return (cfg.get("master") if key == "master" else (cfg.get("leads") or {}).get(key)) or {}


def lead_state(key):
    return _leads.setdefault(key, {"busy": False, "error": None, "started": 0})


LEAD_NAMES = ["Atlas", "Orion", "Polaris", "Juniper", "Sage", "Comet", "Titan", "Aurora", "Cosmo", "Maple", "Onyx", "Indigo", "Saturn", "Cedar", "Halley", "Lyra"]  # their own names, so a lead never shares one with a bot


def lead_name(key):
    if key == "master":
        return "Blip"
    h = 2166136261
    for ch in "lead-" + key + "name":
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return LEAD_NAMES[h % len(LEAD_NAMES)]


def _bot_lines(b, clip):
    name = b.get("botName") or bot_name(b["sessionId"])
    files = list(SESSIONS_DIR.glob(f"*/{b['sessionId']}.jsonl"))
    return [f"- {name} [{b['state']}] «{clip(b['title'], 80)}» id {b['sessionId']}",
            f"  updated {time.strftime('%Y-%m-%d %H:%M', time.localtime(b['updated'] / 1000))}, folder {b['cwd']}",
            f"  transcript {files[0] if files else '-'}",
            f"  last ask: {clip(b.get('lastPrompt'), 200)}",
            f"  last reply: {clip(b.get('lastReply'), 500)}"]


def write_snapshot(key, cfg):
    """Write bots.md for a lead: every project for Blip, only its own project for a project lead."""
    bots, projects = all_bots(cfg)
    clip = lambda t, n: " ".join((t or "").split())[:n]
    lines = [f"# Bots right now ({time.strftime('%Y-%m-%d %H:%M')})", ""]
    if key == "master":
        groups = projects + [{"id": "other", "name": "Unsorted", "path": str(HOME), "about": "sessions not in a project"}]
        sleeping_max = 15
    else:
        groups = [p for p in projects if p["id"] == key]
        sleeping_max = 40
    for p in groups:
        mine = [b for b in bots if b["project"] == p["id"]]
        lines.append(f"## Project {p['name']} (id: {p['id']}) folder {p.get('path')}")
        if p.get("about"):
            lines.append(p["about"])
        if key == "master" and p["id"] != "other":
            said = (transcript(lead_conf(cfg, p["id"]).get("sessionId") or "")[0] or [{}])[-1]
            lines.append(f"Lead bot: {lead_name(p['id'])}" + (f", last said: {clip(said.get('text'), 400)}" if said.get("role") == "assistant" else ""))
        shown = [b for b in mine if b["state"] != "sleeping"] + [b for b in mine if b["state"] == "sleeping"][:sleeping_max]
        for b in shown:
            lines += _bot_lines(b, clip)
        if len(mine) > len(shown):
            lines.append(f"- ...and {len(mine) - len(shown)} older sleeping bots (see the transcripts folder)")
        lines.append("")
    folder = lead_dir(key)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bots.md").write_text("\n".join(lines), encoding="utf-8")
    return projects


NAMES = ["Nova", "Pip", "Echo", "Juno", "Milo", "Iris", "Kiko", "Sol", "Luma", "Bram", "Tavi", "Rumi", "Ozzy", "Wren", "Pixel", "Mochi",
         "Zuzu", "Arlo", "Nimbus", "Quill", "Sora", "Taro", "Vega", "Ziggy", "Bloop", "Cleo", "Dash", "Fern", "Gizmo", "Hiro", "Koda", "Lumen", "Moss", "Nori", "Opal", "Puck"]


def bot_name(sid):
    """Same default name as the page gives (FNV-1a hash of sessionId + "name")."""
    h = 2166136261
    for ch in sid + "name":
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return NAMES[h % len(NAMES)]


def ask_lead(key, text):
    text = (text or "").strip()
    if not text:
        raise ValueError("Type a question first")
    cfg = load_config()
    project = None
    if key != "master":
        project = next((p for p in projects_view(cfg) if p["id"] == key), None)
        if not project:
            raise ValueError("Unknown project")
    st = lead_state(key)
    with _leads_lock:
        if st["busy"]:
            raise ValueError(f"{lead_name(key)} is still thinking about your last question")
        st.update(busy=True, error=None, started=int(time.time() * 1000))
    try:
        projects = write_snapshot(key, cfg)
        with _config_lock:
            cfg = load_config()
            sid = lead_conf(cfg, key).get("sessionId")
            first = not sid or not list(SESSIONS_DIR.glob(f"*/{sid}.jsonl"))
            if first:
                import uuid
                sid = str(uuid.uuid4())
                if key == "master":
                    cfg["master"] = {"sessionId": sid}
                else:
                    cfg.setdefault("leads", {})[key] = {"sessionId": sid}
                save_config(cfg)
        if key == "master":
            prompt = MASTER_PROMPT
            dirs = [str(SESSIONS_DIR)] + [p["path"] for p in projects if p.get("path") and Path(p["path"]).is_dir()]
        else:
            prompt = LEAD_PROMPT.format(name=lead_name(key), project=project["name"], pid=key, folder=project["path"],
                                        about=f"About this project: {project['about']}\n" if project.get("about") else "")
            dirs = [str(SESSIONS_DIR)] + ([project["path"]] if Path(project["path"]).is_dir() else [])
        cmd = [CLAUDE, "-p", "--session-id" if first else "--resume", sid,
               "--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk", "--strict-mcp-config",
               "--append-system-prompt", prompt, "--add-dir", *dirs, "--", text]
    except Exception:
        st["busy"] = False
        raise

    def work():
        try:
            r = subprocess.run(cmd, cwd=lead_dir(key), capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                st["error"] = (r.stderr or r.stdout or f"{lead_name(key)} couldn't answer").strip().splitlines()[-1][:300]
        except Exception as e:
            st["error"] = str(e)
        finally:
            st["busy"] = False
    threading.Thread(target=work, daemon=True).start()
    return sid


def lead_view(key, cfg=None):
    sid = lead_conf(cfg or load_config(), key).get("sessionId")
    msgs, version = transcript(sid) if sid else ([], 0)
    return {"sessionId": sid, "name": lead_name(key), "messages": msgs, "version": version, **lead_state(key)}


def leads_summary(cfg, projects):
    """Small status of every project lead for the bot list (no messages)."""
    return {p["id"]: {"name": lead_name(p["id"]), "hasConversation": bool(lead_conf(cfg, p["id"]).get("sessionId")),
                      **lead_state(p["id"])} for p in projects}


# ---------- opening things on the desktop ----------
def open_terminal(cwd, args):
    cmd = [CLAUDE, *args]
    if IS_MAC:
        line = f"cd {shlex.quote(str(cwd))} && {' '.join(shlex.quote(a) for a in cmd)}"
        script = f'tell application "Terminal" to do script {json.dumps(line)}'
        subprocess.Popen(["osascript", "-e", script, "-e", 'tell application "Terminal" to activate'])
        return
    if IS_WIN:
        subprocess.Popen(["cmd", "/c", "start", "Claude", "cmd", "/k", *cmd], cwd=cwd)
        return
    for term, build in (
        ("gnome-terminal", lambda t: [t, f"--working-directory={cwd}", "--", *cmd]),
        ("konsole", lambda t: [t, "--workdir", str(cwd), "-e", *cmd]),
        ("xfce4-terminal", lambda t: [t, f"--working-directory={cwd}", "-x", *cmd]),
        ("kitty", lambda t: [t, "--directory", str(cwd), *cmd]),
        ("alacritty", lambda t: [t, "--working-directory", str(cwd), "-e", *cmd]),
        ("x-terminal-emulator", lambda t: [t, "-e", *cmd]),
        ("xterm", lambda t: [t, "-e", *cmd]),
    ):
        path = shutil.which(term)
        if path:
            # If blip was started from a terminal tab that is now closed, these point at a dead
            # screen and gnome-terminal fails with "Failed to get screen from object path".
            env = {k: v for k, v in os.environ.items()
                   if k not in ("GNOME_TERMINAL_SCREEN", "GNOME_TERMINAL_SERVICE")}
            proc = subprocess.Popen(build(path), cwd=cwd, env=env, start_new_session=True,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                code = proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                return  # still running: the terminal window is open
            if code != 0:
                err = (proc.stderr.read() or b"").decode(errors="replace").strip().splitlines()
                raise ValueError(f"{term} failed: {err[-1] if err else 'exit code ' + str(code)}")
            return
    raise ValueError("No terminal app found. Run this in a terminal: cd " + str(cwd) + " && " + " ".join(cmd))


def focus_terminal(pid):
    """Bring the gnome-terminal tab that runs process `pid` to the front. True if it worked.
    The process's GNOME_TERMINAL_SCREEN names its tab; gnome-terminal's search provider (the one
    GNOME's overview search uses) can switch to a tab by that id."""
    gdbus = shutil.which("gdbus")
    if IS_MAC or IS_WIN or not gdbus or not pid:
        return False
    try:
        env = (PROC / str(int(pid)) / "environ").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return False
    screen = next((e.split(b"=", 1)[1].decode(errors="replace") for e in env
                   if e.startswith(b"GNOME_TERMINAL_SCREEN=")), "")
    tab = screen.rsplit("/", 1)[-1].replace("_", "-")
    if not re.fullmatch(r"[0-9a-f-]{36}", tab):
        return False
    try:
        r = subprocess.run([gdbus, "call", "--session", "--dest", "org.gnome.Terminal",
                            "--object-path", "/org/gnome/Terminal/SearchProvider",
                            "--method", "org.gnome.Shell.SearchProvider2.ActivateResult", tab, "[]", "0"],
                           capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def open_path(target):
    if IS_MAC:
        subprocess.Popen(["open", target])
    elif IS_WIN:
        os.startfile(target)  # noqa: available on Windows only
    else:
        subprocess.Popen(["xdg-open", target], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- actions ----------
def safe_dir(p):
    p = Path(os.path.expanduser(p or "~")).resolve()
    if not p.is_dir():
        raise ValueError(f"Folder does not exist: {p}")
    return p


def run(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)
    out = (r.stdout + r.stderr).strip()
    if "not trusted" in out.lower():
        raise ValueError(f"Claude Code doesn't trust the folder {shorten(str(cwd))} yet. Open it once in a terminal, answer "
                         "Yes to the trust question, close that terminal, then try again.")
    if r.returncode != 0:
        raise ValueError(out or f"Command failed ({r.returncode})")
    return out


# A background bot keeps the options it was started with (its job's `respawnFlags`) and reuses them each time it
# continues; `claude --bg --resume` with other options starts a copy instead. So Blip continues it without options
# when its keys and extra instructions are unchanged, and otherwise removes only its job record (`claude rm`; the
# conversation stays) and continues it with its old options plus the new ones.
OUR_FLAGS = {"--disallowedTools": 1, "--allowedTools": 1, "--settings": 1, "--append-system-prompt": 1, "--chrome": 0, "--no-chrome": 0}


def job_state(short):
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,64}", str(short or "")):
        return None
    try:
        d = json.loads((CLAUDE_HOME / "jobs" / short / "state.json").read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("respawnFlags"), list) else None


def split_flags(flags):
    """(other options, the options Blip sets: keys and extra instructions)."""
    rest, ours, i = [], [], 0
    while i < len(flags):
        n = OUR_FLAGS.get(flags[i])
        if n is None:
            rest.append(str(flags[i]))
            i += 1
        else:
            ours += [str(f) for f in flags[i:i + 1 + n]]
            i += 1 + n
    return rest, ours


def flags_key(flags):
    """The meaning of Blip's options, ignoring order."""
    out, i = {}, 0
    while i < len(flags):
        f = flags[i]
        if f in ("--chrome", "--no-chrome"):
            out["chrome"] = f
        elif f in ("--disallowedTools", "--allowedTools") and i + 1 < len(flags):
            out[f] = sorted(set(flags[i + 1].split(",")))
            i += 1
        elif f == "--settings" and i + 1 < len(flags):
            try:
                out[f] = sorted(set(json.loads(flags[i + 1])["permissions"]["ask"]))
            except (ValueError, KeyError, TypeError):
                out[f] = flags[i + 1]
            i += 1
        elif f == "--append-system-prompt" and i + 1 < len(flags):
            out[f] = flags[i + 1]
            i += 1
        i += 1
    return out


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if PROC.is_dir():
        return (PROC / str(pid)).exists()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def send_message(sid, bot, live, cwd, data):
    text = (data.get("text") or "").strip()
    if not text:
        raise ValueError("Empty message")
    mode = data.get("mode") or ""  # e.g. a plan approved: go on in another permission mode
    if mode and mode not in RUN_MODES:
        raise ValueError("Unknown permission mode")
    if live.get("kind") == "interactive":
        raise ValueError("This session is open in a terminal. Type there, or close it first.")
    if live.get("kind") == "background" and bot["state"] == "working":
        raise ValueError("This bot is still working. Wait until it is done, or open it in a terminal.")
    if live.get("kind") == "background":
        # No command types into a background session, and one that has finished stays alive (idle):
        # resuming it would start a second copy. So stop it (its conversation is kept) and continue
        # the same session with the message, once it has really stopped. That also lets new keys apply.
        try:
            run([CLAUDE, "stop", live["id"]], cwd)
        except ValueError:  # a paused bot (blocked, waiting for you) has no process: the CLI can't confirm a stop
            if pid_alive(live.get("pid")):
                raise
        for _ in range(40):
            now = live_sessions().get(sid) or {}
            # "stopped" shows a moment before its process exits; continuing it before then starts a copy
            if not now.get("pid") and (now.get("status") or "") not in ("busy", "idle") and not pid_alive(live.get("pid")):
                break
            time.sleep(0.5)
        else:
            raise ValueError("The bot didn't stop in time, so the reply wasn't sent. Try again in a moment.")
    cfg = load_config()
    eff = keys_for(sid, cwd, cfg)
    extra = join_prompt(bot_prompt(cwd, universal_of(sid, cfg)), key_note(eff, key_catalog(cfg)))
    want = [*key_flags(eff), *(["--append-system-prompt", extra] if extra else [])]
    job = job_state(live.get("id")) if live.get("kind") == "background" else None
    if job:
        rest, saved = split_flags(job["respawnFlags"])
        old_mode = next((rest[i + 1] for i, x in enumerate(rest[:-1]) if x == "--permission-mode"), "")
        if mode and mode != old_mode:
            rest = [x for i, x in enumerate(rest) if x != "--permission-mode" and (i == 0 or rest[i - 1] != "--permission-mode")]
            rest += ["--permission-mode", mode]
        if flags_key(saved) == flags_key(want) and not (mode and mode != old_mode):
            want = []  # it keeps its own options
        else:          # new keys or instructions: forget its saved options, keep its conversation
            run([CLAUDE, "rm", live["id"]], cwd)
            want = rest + want + (["-n", str(job["name"])[:60]] if job.get("name") and "-n" not in rest else [])
    elif mode:
        want += ["--permission-mode", mode]
    out = run([CLAUDE, "--bg", "--resume", sid, *want, "--", text], cwd)
    if "copy" in out.lower():
        raise ValueError("Claude Code started a copy of this bot instead of continuing it: " + out[-200:])
    return out


# ---------- deleting a bot and everything Claude Code keeps for it ----------
CLAUDE_HOME = SESSIONS_DIR.parent
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def session_files(sid):
    """What Claude Code keeps for this one session: its conversation (and the folder of its subagents and
    tool results), file checkpoints, environment, todos, debug log, plans and background-job record.
    Shared things (prompt history, paste cache) are not listed here."""
    if not UUID_RE.fullmatch(sid or ""):
        raise ValueError("Not a session id")
    found = []
    for pattern in (f"projects/*/{sid}.jsonl", f"projects/*/{sid}", f"file-history/{sid}", f"session-env/{sid}",
                    f"todos/{sid}*", f"debug/{sid}*", f"plans/*{sid}*"):
        found += CLAUDE_HOME.glob(pattern)
    for state in CLAUDE_HOME.glob("jobs/*/state.json"):
        try:
            job = json.loads(state.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(job, dict) and sid in (job.get("sessionId"), job.get("resumeSessionId")):
            found.append(state.parent)
    root = CLAUDE_HOME.resolve()
    return [f for f in dict.fromkeys(found) if f.is_symlink() or str(f.resolve()).startswith(str(root) + os.sep)]


def path_size(f):
    if f.is_symlink() or f.is_file():
        return f.lstat().st_size
    return sum(x.lstat().st_size for x in f.rglob("*") if x.is_file() and not x.is_symlink())


def drop_from_history(sid):
    """Remove this session's lines from ~/.claude/history.jsonl (the prompt history shared by every session).
    The file is replaced only if nobody wrote to it meanwhile. Returns how many lines went."""
    f = CLAUDE_HOME / "history.jsonl"
    for _ in range(5):
        try:
            before = f.stat()
            data = f.read_bytes()
        except OSError:
            return 0
        keep, dropped = [], 0
        for line in data.splitlines(keepends=True):
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if isinstance(row, dict) and row.get("sessionId") == sid:
                dropped += 1
            else:
                keep.append(line)
        if not dropped:
            return 0
        tmp = f.with_name(f".history.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(b"".join(keep))
        os.chmod(tmp, before.st_mode & 0o777)
        now = f.stat()
        if (now.st_size, now.st_mtime_ns) == (before.st_size, before.st_mtime_ns):
            os.replace(tmp, f)
            return dropped
        tmp.unlink()
        time.sleep(0.2)
    return 0


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def fmt_size(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1024 ** 2 else f"{n / 1024 ** 2:.1f} MB"


def take_out_of_flow(wf, sid):
    """Remove a bot's boxes from a workflow that isn't running, with their arrows and anything queued for them."""
    gone = {n["id"] for n in wf.get("nodes", []) if n.get("sid") == sid}
    wf["nodes"] = [n for n in wf.get("nodes", []) if n["id"] not in gone]
    wf["edges"] = [e for e in wf.get("edges", []) if e.get("from") not in gone and e.get("to") not in gone]
    wf["queue"] = [q for q in wf.get("queue") or [] if q.get("to") not in gone and q.get("from") not in gone]
    wf["active"] = {k: v for k, v in (wf.get("active") or {}).items() if k not in gone}


def remove_job(short, cwd, name, discard=False):
    """`claude rm` a background bot. It refuses while its own worktree holds work found nowhere else; then say so
    plainly, or with discard=True throw that work away the way the CLI allows (its discard token)."""
    try:
        return run([CLAUDE, "rm", short], cwd)
    except ValueError as e:
        msg = str(e)
        if "worktree" not in msg.lower():
            raise
    tree = re.search(r"worktree is still at [“\"]([^”\"]+)", msg)
    branch = re.search(r"on [“\"](worktree-[^”\"]+)", msg)
    token = re.search(r"--discard-unpushed (\S+)", msg)
    if not discard:
        what = "commits that were never pushed" if "unpushed" in msg else "changes that were never committed"
        raise ValueError(f"{name} has work in its own copy{' (' + branch.group(1) + ')' if branch else ''} that isn't saved "
                         f"anywhere else: {what}. Deleting it loses that work. Open the copy to keep what you need, or delete it with its copy.")
    if not token and tree and Path(tree.group(1)).is_dir():
        # Only uncommitted changes: the CLI gives a discard token for commits, so commit them on its own branch first.
        wt = tree.group(1)
        subprocess.run(["git", "-C", wt, "add", "-A"], capture_output=True, timeout=30)
        subprocess.run(["git", "-C", wt, "-c", "user.name=Blip", "-c", "user.email=blip@localhost", "commit", "-q", "--no-verify",
                        "-m", "Discarded with the bot in Blip"], capture_output=True, timeout=30)
        try:
            return run([CLAUDE, "rm", short], cwd)
        except ValueError as e:
            token = re.search(r"--discard-unpushed (\S+)", str(e))
    if not token:
        raise ValueError(f"Claude Code wouldn't remove {name}'s copy. Open it in a terminal and run: claude rm {short}")
    return run([CLAUDE, "rm", short, "--discard-unpushed", token.group(1)], cwd)


def delete_bot(sid, bot, live, cwd, remove_from_flows=False, discard_copy=False):
    name = f'{bot.get("botName") or bot_name(sid)} ("{bot.get("title") or sid[:8]}")'
    if live.get("kind") == "interactive":
        raise ValueError(f"{name} is open in a terminal. Close it there first, then delete it.")
    if bot["state"] == "working":
        raise ValueError(f"{name} is still working. Stop it first, then delete it.")
    cfg = load_config()
    used = [w for w in cfg.get("workflows", []) if any(n.get("sid") == sid for n in w.get("nodes", []))]
    names = lambda ws: ", ".join(f'"{w.get("name") or "a workflow"}"' for w in ws)
    running = [w for w in used if w.get("status") in FLOW_LIVE]
    if running:
        raise ValueError(f"{name} is in the running workflow {names(running)}. Pause or stop it first.")
    if used and not remove_from_flows:
        raise ValueError(f"{name} is part of the workflow {names(used)}. Take it out of the workflow first.")
    if live.get("kind") == "background":
        if bot["state"] != "done":
            run([CLAUDE, "stop", live["id"]], cwd)
        remove_job(live["id"], cwd, name, discard_copy)  # refuses (and we stop) if its worktree has unsaved work
    for w in used:
        def drop(wf):
            if wf.get("status") in FLOW_LIVE:  # it started meanwhile: leave it alone
                raise ValueError(f"The workflow {names([wf])} started meanwhile. Pause or stop it, then delete {name}.")
            take_out_of_flow(wf, sid)
        flow_update(w["id"], drop)
    files = session_files(sid)
    size = sum(path_size(f) for f in files)
    for f in files:
        if f.is_symlink() or f.is_file():
            f.unlink(missing_ok=True)
        else:
            shutil.rmtree(f, ignore_errors=True)
    for folder in {f.parent for f in files if f.parent.parent == SESSIONS_DIR}:
        for empty in (folder / "memory", folder):  # it was this folder's only bot: nothing left to keep
            try:
                empty.rmdir()
            except OSError:
                pass
    lines = drop_from_history(sid)
    with _config_lock:
        cfg = load_config()
        cfg["sessions"].pop(sid, None)
        cfg["bots"].pop(sid, None)
        (cfg.get("keyUntil") or {}).pop(sid, None)  # its keys, under its full or its short id
        for k in [k for k in (cfg.get("botKeys") or {}) if k and sid.startswith(k)]:
            cfg["botKeys"].pop(k)
        for k in [k for k in (cfg.get("made") or {}) if k and sid.startswith(k)]:
            cfg["made"].pop(k)
        save_config(cfg)
    return (f"Deleted {name}: {plural(len(files), 'item')} ({fmt_size(size)})"
            + (f" and {plural(lines, 'line')} of prompt history" if lines else "")
            + (f", and took it out of {names(used)}" if used else "") + ". Files it made in your project stay.")


def slugify(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "project"
    slug, i = base, 2
    while slug in taken or slug == "other":
        slug, i = f"{base}-{i}", i + 1
    return slug


SETTINGS_ACTIONS = {"master-new", "project-save", "project-delete", "assign", "bot-name", "context-share", "universal-save", "universal-delete", "keys-save"}
CONTEXT_ACTIONS = {"context-note", "memory-forget", "reach-save"}
CONN_ACTIONS = {"conn-signin", "conn-add", "conn-remove"}
FLOW_ACTIONS = {"flow-new", "flow-save", "flow-run", "flow-pause", "flow-resume", "flow-stop", "flow-delete"}
BOT_ACTIONS = {"message", "terminal", "stop", "logs", "delete", "fork", "block-ok", "undo-file"}
RUN_MODES = {"auto", "manual", "acceptEdits", "plan"}  # never bypassPermissions from a web page
RUN_MODELS = {"opus", "sonnet", "haiku", "fable"}


def run_options(data):
    """--permission-mode / --model for a new bot, from short lists only."""
    out, mode, model = [], data.get("mode") or "", data.get("model") or ""
    if mode:
        if mode not in RUN_MODES:
            raise ValueError("Unknown permission mode")
        out += ["--permission-mode", mode]
    if model:
        if model not in RUN_MODELS:
            raise ValueError("Unknown model")
        out += ["--model", model]
    return out


def act(action, data):
    if action not in SETTINGS_ACTIONS | BOT_ACTIONS | FLOW_ACTIONS | CONTEXT_ACTIONS | CONN_ACTIONS | {"ask", "project-terminal", "open", "new", "ask-answer", "live-set"}:
        raise ValueError("Unknown action")
    if action in CONTEXT_ACTIONS:
        return context_act(action, data)
    if action in CONN_ACTIONS:
        return conn_act(action, data, load_config())
    if action in FLOW_ACTIONS:
        return flow_act(action, data)
    if action == "ask-answer":
        return answer_ask(data)
    if action == "live-set":
        return hooks_set(bool(data.get("on")))
    if action in SETTINGS_ACTIONS:
        with _config_lock:
            return _act(action, data)
    return _act(action, data)


def _act(action, data):
    cfg = load_config()

    if action == "ask":
        return ask_lead(data.get("project") or "master", data.get("text"))
    if action == "master-new":
        key = data.get("project") or "master"
        if lead_state(key)["busy"]:
            raise ValueError(f"Wait until {lead_name(key)} has answered")
        if key == "master":
            cfg.pop("master", None)
        else:
            (cfg.get("leads") or {}).pop(key, None)
        lead_state(key)["error"] = None
        save_config(cfg)
        return "New conversation"

    if action == "project-save":
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("Give the project a name")
        color = data.get("color") or "#5b8def"
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError("Colour must look like #5b8def")
        folder = Path(os.path.expanduser((data.get("folder") or "").strip() or "~"))
        folder.mkdir(parents=True, exist_ok=True)
        before = next((p for p in cfg["projects"] if p["id"] == data.get("id")), {})
        shared = {l.get("target") for l in before.get("links") or [] if l.get("share")}
        links = [{"label": str(l.get("label", ""))[:40], "target": str(l.get("target", ""))[:500],
                  "share": bool(l["share"]) if "share" in l else str(l.get("target", ""))[:500] in shared}
                 for l in data.get("links") or [] if l.get("label") and l.get("target")]
        upload = (data.get("uploadFolder") or "inbox").strip().strip("/\\") or "inbox"
        if ".." in Path(upload).parts or Path(upload).is_absolute():
            raise ValueError("Upload folder must be a folder name inside the project, like inbox")
        tasks = [str(t).strip()[:300] for t in data.get("tasks") or [] if str(t).strip()][:12]
        entry = {"name": name[:40], "icon": (data.get("icon") or "📁")[:4], "color": color,
                 "folder": shorten(str(folder.resolve())), "about": (data.get("about") or "")[:120], "links": links,
                 "uploadFolder": upload, "tasks": tasks}
        existing = next((p for p in cfg["projects"] if p["id"] == data.get("id")), None)
        if existing:
            existing.update(entry)
            pid = existing["id"]
        else:
            pid = slugify(name, {p["id"] for p in cfg["projects"]})
            cfg["projects"].append({"id": pid, **entry})
        save_config(cfg)
        return pid

    if action == "project-delete":
        pid = data.get("id")
        cfg["projects"] = [p for p in cfg["projects"] if p["id"] != pid]
        cfg["sessions"] = {k: v for k, v in cfg["sessions"].items() if v != pid}
        (cfg.get("leads") or {}).pop(pid, None)
        save_config(cfg)
        return "Project removed (its sessions and files are untouched)"

    if action == "project-terminal":
        p = next((p for p in projects_view(cfg) if p["id"] == data.get("id")), None)
        if not p:
            raise ValueError("Unknown project")
        open_terminal(safe_dir(p["path"]), [])
        return "Opened Claude in a new terminal"

    if action == "open":
        target = (data.get("target") or "").strip()
        if re.match(r"https?://", target):
            webbrowser.open(target)
            return "Opened"
        # Local paths: only inside a project folder, so the page can't open arbitrary files.
        path = Path(os.path.expanduser(target)).resolve()
        roots = [Path(p["path"]) for p in projects_view(cfg)]
        if not any(path == r or r in path.parents for r in roots):
            raise ValueError("Only links inside a project folder can be opened")
        if not path.exists():
            raise ValueError(f"Not found: {shorten(str(path))}")
        open_path(str(path))
        return "Opened"

    if action == "assign":
        pid = data.get("project")
        if pid != "other" and not any(p["id"] == pid for p in cfg["projects"]):
            raise ValueError("Unknown project")
        cfg["sessions"][data["sessionId"]] = pid
        save_config(cfg)
        return "Moved"

    if action == "context-share":
        p = next((q for q in cfg["projects"] if q["id"] == data.get("project")), None)
        link = next((l for l in (p or {}).get("links") or [] if l.get("target") == data.get("target")), None)
        if not link:
            raise ValueError("Unknown link")
        link["share"] = bool(data.get("share"))
        save_config(cfg)
        return f'Bots now get "{link["label"]}"' if link["share"] else f'"{link["label"]}" is only for you now'

    if action == "universal-save":
        uid = universal_save(cfg, data)
        save_config(cfg)
        return uid

    if action == "universal-delete":
        uid = data.get("id")
        if not any(t["id"] == uid for t in cfg.get("universal") or []):
            raise ValueError("Unknown universal bot")
        cfg["universal"] = [t for t in cfg["universal"] if t["id"] != uid]
        cfg["made"] = {k: v for k, v in (cfg.get("made") or {}).items() if v != uid}
        save_config(cfg)
        return "Universal bot removed. The bots made from it stay, as ordinary bots."

    if action == "keys-save":
        return keys_save(cfg, data)

    if action == "bot-name":
        name = (data.get("name") or "").strip()[:24]
        if name:
            cfg["bots"].setdefault(data["sessionId"], {})["name"] = name
        else:
            cfg["bots"].pop(data["sessionId"], None)
        save_config(cfg)
        return "Renamed"

    if action == "new":
        cwd = safe_dir(data.get("cwd"))
        task = (data.get("task") or "").strip()
        if not task:
            raise ValueError("Write a task for the new bot")
        tpl = None
        if data.get("universal"):
            tpl = next((t for t in cfg.get("universal") or [] if t["id"] == data["universal"]), None)
            if not tpl:
                raise ValueError("That universal bot is gone")
            data = {"mode": tpl.get("mode"), "model": tpl.get("model"), **{k: v for k, v in data.items() if v}}
        own = clean_keys(data.get("keys"), key_catalog(cfg))
        eff = keys_for("", cwd, cfg, tpl=tpl, own=own)
        cmd = [CLAUDE, "--bg", *run_options(data), *key_flags(eff)]
        name = (data.get("name") or "").strip() or (tpl["name"] if tpl else "")
        if name:
            cmd += ["-n", name]
        extra = join_prompt(bot_prompt(cwd, tpl) if data.get("shareContext", True) else (universal_prompt(tpl) if tpl else ""),
                            key_note(eff, key_catalog(cfg)))
        if extra:
            cmd += ["--append-system-prompt", extra]
        out = run(cmd + ["--", task], cwd)
        m = re.search(r"claude (?:attach|logs|stop) ([0-9a-f]{6,})", out or "")
        if m and (tpl or own):
            with _config_lock:
                c = load_config()
                if tpl:
                    c.setdefault("made", {})[m.group(1)] = tpl["id"]
                if own:
                    c.setdefault("botKeys", {})[m.group(1)] = own
                save_config(c)
        return out

    sid = data.get("sessionId", "")
    bots, _ = all_bots(cfg)
    bot = next((b for b in bots if b["sessionId"] == sid), None)
    if not bot:
        raise ValueError("Session not found")
    live = bot.get("live") or {}
    cwd = safe_dir(bot.get("cwd") or "~")

    if action == "block-ok":
        return dismiss_block(sid)

    if action == "undo-file":
        return undo_file(sid, bot, data.get("path") or "", data.get("expect") or "")

    if action == "fork":  # "try another way": a copy of the conversation that goes on in the background
        text = (data.get("text") or "").strip()
        if not text:
            raise ValueError("Tell the copy what to do differently")
        if not any(SESSIONS_DIR.glob(f"*/{sid}.jsonl")):
            raise ValueError("This bot has no conversation to copy yet")
        name = (bot.get("botName") or bot_name(sid)) + " (another way)"
        eff = keys_for(sid, cwd, cfg)
        extra = join_prompt(bot_prompt(cwd, universal_of(sid, cfg)), key_note(eff, key_catalog(cfg)))
        out = run([CLAUDE, "--bg", "--resume", sid, "--fork-session", "-n", name, *run_options(data),
                   *key_flags(eff), *(["--append-system-prompt", extra] if extra else []), "--", text], cwd)
        m = re.search(r"claude (?:attach|logs|stop) ([0-9a-f]{6,})", out or "")
        own = own_keys(sid, cfg)
        if m and own:
            with _config_lock:
                c = load_config()
                c.setdefault("botKeys", {})[m.group(1)] = dict(own)
                save_config(c)
        return out

    if action == "delete":
        return delete_bot(sid, bot, live, cwd, bool(data.get("removeFromFlows")), bool(data.get("discardCopy")))

    if action == "message" and held_ask(sid):
        # It is waiting on a permission question Blip holds: the reply is the answer ("no, do this instead").
        answer_ask({"id": held_ask(sid)["id"], "choice": "deny", "message": data.get("text")})
        return "Sent. It got your answer instead of the permission it asked for."

    if action == "message":
        # One reply at a time per bot: a double click must not start a second copy of the session.
        with _sending_lock:
            if sid in _sending:
                raise ValueError("Already sending a message to this bot. Wait a moment.")
            _sending.add(sid)
        try:
            return send_message(sid, bot, live, cwd, data)
        finally:
            with _sending_lock:
                _sending.discard(sid)

    if action == "terminal":
        release_asks(sid)  # its own permission prompt shows in the terminal
        if live.get("kind") == "interactive":
            if focus_terminal(live.get("pid")):
                return "Switched to its terminal window"
            raise ValueError(f"Already open in a terminal window (process {live.get('pid')}), "
                             "but Blip can't bring that window to the front. Look for it in your open windows.")
        open_terminal(cwd, ["attach", live["id"]] if live.get("kind") == "background"
                      else [*key_flags(keys_for(sid, cwd, cfg)), "--resume", sid])
        return "Opened in a new terminal"

    if action == "stop":
        if live.get("kind") != "background":
            raise ValueError("Only background bots can be stopped from here.")
        return run([CLAUDE, "stop", live["id"]], cwd) or "Stopped"

    if action == "logs":
        if live.get("kind") != "background":
            raise ValueError("Logs are only available for background bots.")
        return run([CLAUDE, "logs", live["id"]], cwd)

    raise ValueError("Unknown action")


# ---------- workflows: bots you connect on a canvas ----------
# A workflow is a graph you draw on its canvas page: a Start node, existing bots of the project, and a
# Goal node, joined by arrows. Start's arrows give the first bots their first message. When a bot the
# workflow sent something to finishes its turn, its reply goes along each of its arrows to the next bots,
# with the arrow's own context added. A bot with an arrow to Goal decides when it's done: it writes the
# done word on a line of its own. The workflow also ends after maxHandoffs hand-offs, or when every
# branch has ended. With "approve" on, it waits for you before each hand-off is sent. The bots are your
# own existing sessions: Blip only sends them messages, the way you would from their chat.
FLOW_TICK = float(os.environ.get("BLIP_FLOW_TICK", "4"))
FLOW_SETTLE = float(os.environ.get("BLIP_FLOW_SETTLE", "8"))  # a reply counts once its transcript is this many seconds quiet
FLOW_DONE = "APPROVED"
FLOW_LIVE = {"running", "needs-you", "waiting"}  # statuses the engine looks after
FLOW_EDITABLE = {"draft", "paused", "finished", "stopped", "failed"}
_flow_wake = threading.Event()
_flow_lock = threading.Lock()


def flow_find(cfg, fid):
    wf = next((w for w in cfg.get("workflows") or [] if w["id"] == fid), None)
    if not wf:
        raise ValueError("Unknown workflow")
    return wf


def flow_update(fid, fn):
    """Change one workflow in the settings file (fn gets it and may change it)."""
    with _config_lock:
        cfg = load_config()
        wf = next((w for w in cfg.get("workflows") or [] if w["id"] == fid), None)
        if wf is None:
            return None
        fn(wf)
        wf["log"] = wf.get("log", [])[-80:]
        save_config(cfg)
        return wf


def flow_log(wf, frm, to, text, edges=()):
    wf.setdefault("log", []).append({"t": int(time.time() * 1000), "from": frm, "to": to, "text": (text or "")[:12000],
                                     "edges": list(edges)})


def flow_passes(edge, reply):
    """An arrow's condition: always, or only if the reply does / doesn't contain some text."""
    when, match = edge.get("when") or "always", (edge.get("match") or "").lower()
    if when == "always" or not match:
        return True
    found = match in (reply or "").lower()
    return found if when == "contains" else not found


def flow_view(wf):
    return {**wf, "log": (wf.get("log") or [])[-40:]}


def flow_node(wf, nid):
    return next((n for n in wf["nodes"] if n["id"] == nid), None)


def flow_role(wf, nid):
    n = flow_node(wf, nid)
    return "Start" if nid == "start" else "Goal" if nid == "goal" else (n or {}).get("role") or "Bot"


def flow_intro(wf, nid):
    n = flow_node(wf, nid)
    ins = [flow_role(wf, e["from"]) for e in wf["edges"] if e["to"] == nid and e["from"] != "start"]
    outs = [flow_role(wf, e["to"]) for e in wf["edges"] if e["from"] == nid and e["to"] != "goal"]
    judge = any(e["from"] == nid and e["to"] == "goal" for e in wf["edges"])
    return (f'[Blip workflow "{wf["name"]}"] You are now the {n["role"]} in a workflow: Claude Code bots that pass work '
            f"to each other.\nGoal of the whole workflow: {wf['goal']}\n"
            + (f"Your part: {n['brief']}\n" if n.get("brief") else "")
            + (f"You get work from: {', '.join(ins)}.\n" if ins else "")
            + (f"Your final reply is passed to: {', '.join(outs)}, so end every turn with a short summary of what you did "
               "and exactly what they should do next.\n" if outs else "")
            + (f"You decide when the goal is reached: then, and only if nothing is left to fix, write {FLOW_DONE} on a line "
               "of its own at the very end.\n" if judge
               else f"Never write {FLOW_DONE} on a line of its own: another bot decides when the work is done.\n")
            + "Don't stop to ask the user unless you really must.")


def flow_message(wf, edge, reply):
    """What travels along an arrow: the sender's reply (if the arrow passes it) and the arrow's context."""
    parts = []
    if edge["from"] != "start" and edge.get("passReply", True):
        frm = flow_node(wf, edge["from"])
        parts.append(f"From the {frm['role']}:\n\n{(reply or '')[:8000]}")
    if edge.get("context"):
        parts.append(("Context and instructions: " if parts else "") + edge["context"])
    if not parts:
        parts.append("Start on your part of the goal.")
    return "\n\n".join(parts)


def flow_reply(sid, since_turns):
    """The bot's last reply if it answered since we sent it something, else None."""
    files = list(SESSIONS_DIR.glob(f"*/{sid}.jsonl")) if re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid or "") else []
    if not files:
        return None
    sf = session_file(files[0])
    if sf.turns > since_turns and sf.msgs and sf.msgs[-1]["role"] == "assistant" and time.time() - sf.mtime >= FLOW_SETTLE:
        return sf.msgs[-1]["text"]
    return None


def flow_tick_one(wf, cfg, bots):
    """Move one live workflow along. Returns a function that applies the change, or None."""
    active, queue = dict(wf.get("active") or {}), list(wf.get("queue") or [])
    log, extra = [], {}
    for nid, exp in list(active.items()):
        n = flow_node(wf, nid)
        bot = bots.get(n["sid"]) if n else None
        state = bot["state"] if bot else "sleeping"
        if state == "working":
            continue
        if state == "needs-you":
            extra.update(status="needs-you", note=f"The {n['role']} is asking you something. Answer in its chat.", ask=n["sid"])
            continue
        reply = flow_reply(n["sid"] if n else "", exp.get("turns", 0))
        if reply is None:
            continue
        del active[nid]
        outs = [e for e in wf["edges"] if e["from"] == nid]
        if any(e["to"] == "goal" for e in outs) and re.search(rf"^\W*{FLOW_DONE}\W*$", reply, re.M):
            log.append((n["role"], "Goal", reply, [e["id"] for e in outs if e["to"] == "goal"]))
            extra.update(status="finished", note=f"The {n['role']} approved the work.", ask=None)
            queue = []
            break
        nexts = [e for e in outs if e["to"] != "goal" and flow_passes(e, reply)]
        log.append((n["role"], ", ".join(flow_role(wf, e["to"]) for e in nexts) or None, reply, [e["id"] for e in nexts]))
        for e in nexts:
            queue.append({"edge": e["id"], "to": e["to"], "from": nid, "text": flow_message(wf, e, reply),
                          "ok": not (wf.get("approve") or e.get("approve"))})
    if extra.get("status") != "finished":
        if not any(bots.get((flow_node(wf, a) or {}).get("sid"), {}).get("state") == "needs-you" for a in active):
            extra.update(ask=None)
            if wf["status"] == "needs-you":
                extra.setdefault("status", "running")
                extra.setdefault("note", "")
        # Send what may go: approved, and its bot isn't busy with something else.
        sent = []
        for q in queue:
            if not q.get("ok") or q["to"] in active:
                continue
            if q["from"] != "start" and wf["handoffs"] + sum(s["from"] != "start" for s in sent) >= wf["maxHandoffs"]:
                continue
            n = flow_node(wf, q["to"])
            bot = bots.get(n["sid"])
            if not bot:
                raise ValueError(f"The {n['role']} bot's session is gone. Pick another bot on the canvas.")
            if bot["state"] == "working":
                continue  # wait until it's free
            text = q["text"]
            if q["to"] not in (wf.get("introduced") or []) and q["to"] not in [s["to"] for s in sent]:
                text = flow_intro(wf, q["to"]) + "\n\n" + text
            send_message(n["sid"], bot, bot.get("live") or {}, safe_dir(bot.get("cwd") or "~"), {"text": text})
            active[q["to"]] = {"turns": bot.get("turns", 0), "since": int(time.time() * 1000)}
            sent.append(q)
        queue = [q for q in queue if q not in sent]
        counted = sum(1 for s in sent if s["from"] != "start")
        if any(not q.get("ok") for q in queue) and not extra.get("status") == "needs-you":
            extra.update(status="waiting", note="A hand-off is ready. Check it and send it on.")
        elif queue and all(q.get("ok") for q in queue) and wf["handoffs"] + counted >= wf["maxHandoffs"] and not active:
            extra.update(status="finished", note=f"Stopped after {wf['maxHandoffs']} hand-offs (the limit). Raise it and resume to go on.")
        elif not queue and not active:
            extra.update(status="finished", note="Every branch ended without the goal being approved.")
    else:
        sent, counted = [], 0

    if not (log or sent or extra or queue != (wf.get("queue") or [])):
        return None

    def apply(w):
        mine, note = w["status"], w.get("note", "")
        for frm, to, text, ids in log:
            flow_log(w, frm, to, text, ids)
        w["active"], w["queue"] = active, queue
        w["handoffs"] = w.get("handoffs", 0) + counted
        w["introduced"] = sorted(set(w.get("introduced") or []) | {s["to"] for s in sent})
        w.update(extra)
        if mine not in FLOW_LIVE:  # you paused or stopped it meanwhile: keep that
            w["status"], w["note"] = mine, note
    return apply


def flow_tick():
    with _flow_lock:
        cfg = load_config()
        live = [w for w in cfg.get("workflows") or [] if w.get("status") in FLOW_LIVE]
        if not live:
            return
        bots = {b["sessionId"]: b for b in all_bots(cfg)[0]}
        for wf in live:
            try:
                change = flow_tick_one(wf, cfg, bots)
            except Exception as e:  # show the problem on the workflow instead of retrying forever
                err = str(e)
                flow_update(wf["id"], lambda w: w.update(status="failed", note=err))
                continue
            if change:
                flow_update(wf["id"], change)


def flow_engine():
    while True:
        _flow_wake.wait(FLOW_TICK)
        _flow_wake.clear()
        try:
            flow_tick()
        except Exception:
            pass


def flow_clean(data, old):
    """The canvas from the page, checked: nodes, arrows and settings."""
    nodes, seen = [], set()
    for n in data.get("nodes") or []:
        nid, kind = str(n.get("id") or ""), n.get("kind")
        if not re.fullmatch(r"[\w-]{1,24}", nid) or nid in seen or kind not in ("start", "goal", "bot"):
            continue
        if kind != "bot" and nid != kind:
            continue
        node = {"id": nid, "kind": kind, "x": max(0, min(4000, int(n.get("x") or 0))), "y": max(0, min(3000, int(n.get("y") or 0)))}
        if kind == "bot":
            if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", n.get("sid") or ""):
                continue
            node.update(sid=n["sid"], role=(str(n.get("role") or "").strip() or "Bot")[:24], brief=str(n.get("brief") or "").strip()[:1500])
        nodes.append(node)
        seen.add(nid)
    for kind, x in (("start", 30), ("goal", 540)):
        if kind not in seen:
            nodes.append({"id": kind, "kind": kind, "x": x, "y": 220})
    if sum(n["kind"] == "bot" for n in nodes) > 12:
        raise ValueError("A workflow can have up to 12 bots")
    sids = [n["sid"] for n in nodes if n["kind"] == "bot"]
    if len(sids) != len(set(sids)):
        raise ValueError("Each bot can be on the canvas once")
    ids = {n["id"] for n in nodes}
    edges, pairs = [], set()
    for e in data.get("edges") or []:
        f, t = e.get("from"), e.get("to")
        if f not in ids or t not in ids or f == t or t == "start" or f == "goal" or (f, t) in pairs or (f == "start" and t == "goal"):
            continue
        pairs.add((f, t))
        when = e.get("when") if e.get("when") in ("contains", "not-contains") and f != "start" and t != "goal" else "always"
        edges.append({"id": str(e.get("id") or f"{f}-{t}")[:40], "from": f, "to": t,
                      "context": str(e.get("context") or "").strip()[:3000], "passReply": e.get("passReply", True) is not False,
                      "when": when, "match": str(e.get("match") or "").strip()[:80] if when != "always" else "",
                      "approve": bool(e.get("approve")) and f != "start" and t != "goal"})
    if len(edges) > 40:
        raise ValueError("Too many arrows")
    return {"name": (str(data.get("name") or "").strip() or old.get("name") or "Workflow")[:40],
            "goal": str(data.get("goal") if data.get("goal") is not None else old.get("goal", "")).strip()[:4000],
            "maxHandoffs": max(1, min(50, int(data.get("maxHandoffs") or old.get("maxHandoffs") or 8))),
            "approve": bool(data["approve"]) if "approve" in data else old.get("approve", False),
            "nodes": nodes, "edges": edges}


def flow_act(action, data):
    fid = data.get("id")
    if action == "flow-new":
        with _config_lock:
            cfg = load_config()
            if not any(p["id"] == data.get("project") for p in cfg["projects"]):
                raise ValueError("Pick a project for the workflow")
            fid = uuid.uuid4().hex[:10]
            wf = {"id": fid, "project": data["project"], "status": "draft", "note": "", "handoffs": 0, "active": {},
                  "queue": [], "introduced": [], "created": int(time.time() * 1000), "log": [],
                  **flow_clean({"name": data.get("name") or "New workflow", "goal": data.get("goal") or ""}, {})}
            cfg.setdefault("workflows", []).append(wf)
            save_config(cfg)
        return fid
    if action == "flow-save":
        def save(w):
            clean = flow_clean(data, w)
            if w["status"] in FLOW_LIVE:  # while it runs, only names, places and settings change
                pos = {n["id"]: (n["x"], n["y"]) for n in clean["nodes"]}
                for n in w["nodes"]:
                    n["x"], n["y"] = pos.get(n["id"], (n["x"], n["y"]))
                w.update(name=clean["name"], maxHandoffs=clean["maxHandoffs"])
                return
            w.update(clean)
        with _config_lock:
            if not flow_update(fid, save):
                raise ValueError("Unknown workflow")
        return "Saved"
    if action == "flow-run":
        cfg = load_config()
        wf = flow_find(cfg, fid)
        if wf["status"] in FLOW_LIVE:
            raise ValueError("It is already running")
        if not wf.get("goal"):
            raise ValueError("Write the goal first")
        starts = [e for e in wf["edges"] if e["from"] == "start"]
        if not starts:
            raise ValueError("Connect Start to the bot that should begin")
        bots = {b["sessionId"]: b for b in all_bots(cfg)[0]}
        for n in wf["nodes"]:
            b = bots.get(n.get("sid")) if n["kind"] == "bot" else True
            if not b:
                raise ValueError(f"The {n['role']} bot's session is gone. Pick another bot.")
            if n["kind"] == "bot" and (b.get("live") or {}).get("kind") == "interactive":
                raise ValueError(f"The {n['role']} bot is open in a terminal. Close it there first, so the workflow can send it messages.")

        def run_it(w):
            w.update(status="running", note="", handoffs=0, active={}, introduced=[], ask=None,
                     queue=[{"edge": e["id"], "to": e["to"], "from": "start", "text": flow_message(w, e, ""), "ok": True}
                            for e in w["edges"] if e["from"] == "start"])
            flow_log(w, None, ", ".join(flow_role(w, e["to"]) for e in starts), w["goal"], [e["id"] for e in starts])
        flow_update(fid, run_it)
        _flow_wake.set()
        return "Workflow started"
    if action == "flow-pause":
        if not flow_update(fid, lambda w: w.update(status="paused", note="Paused. A bot that is working finishes its turn first.")
                           if w["status"] in FLOW_LIVE else None):
            raise ValueError("Unknown workflow")
        return "Paused"
    if action == "flow-resume":
        texts = data.get("texts") or {}

        def resume(w):
            if w["status"] not in ("paused", "waiting", "finished", "failed", "stopped"):
                return
            if data.get("maxHandoffs"):
                w["maxHandoffs"] = max(1, min(50, int(data["maxHandoffs"])))
            if not w.get("queue") and not w.get("active"):
                raise ValueError("Nothing is left to do. Press Run to start it again.")
            if w["status"] == "finished" and w["handoffs"] >= w["maxHandoffs"]:
                w["maxHandoffs"] = min(50, w["handoffs"] + 4)
            for i, q in enumerate(w.get("queue") or []):
                if str(i) in texts:
                    q["text"] = str(texts[str(i)])[:12000]
                q["ok"] = True
            w.update(status="running", note="")
        with _config_lock:
            if not flow_update(fid, resume):
                raise ValueError("Unknown workflow")
        _flow_wake.set()
        return "Running"
    if action == "flow-stop":
        cfg = load_config()
        wf = flow_find(cfg, fid)
        bots = {b["sessionId"]: b for b in all_bots(cfg)[0]}
        stopped = 0
        for nid in wf.get("active") or {}:
            sid = (flow_node(wf, nid) or {}).get("sid")
            live = (bots.get(sid) or {}).get("live") or {}
            if live.get("kind") == "background" and bots[sid]["state"] in ("working", "needs-you"):
                try:
                    run([CLAUDE, "stop", live["id"]], HOME)
                    stopped += 1
                except ValueError:
                    pass
        flow_update(fid, lambda w: w.update(status="stopped", note="Stopped by you.", queue=[], active={}, ask=None))
        return "Workflow stopped" + (f" ({stopped} bot{'s' if stopped != 1 else ''} stopped)" if stopped else "")
    if action == "flow-delete":
        with _config_lock:
            cfg = load_config()
            wf = flow_find(cfg, fid)
            if wf["status"] in FLOW_LIVE:
                raise ValueError("Stop the workflow first")
            cfg["workflows"] = [w for w in cfg["workflows"] if w["id"] != fid]
            save_config(cfg)
        return "Workflow removed (its bots and their work are kept)"
    raise ValueError("Unknown action")


# ---------- uploads ----------
MAX_UPLOAD = 300 * 1024 * 1024  # 300 MB per file


def safe_filename(name):
    name = Path(name.replace("\\", "/")).name
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip().lstrip(".")
    return name[:180] or "file"


def save_upload(project_id, filename, length, stream):
    """Save one uploaded file into the project's upload folder and return where it went."""
    if length <= 0 or length > MAX_UPLOAD:
        raise ValueError("File is empty or larger than 300 MB")
    p = next((p for p in projects_view(load_config()) if p["id"] == project_id), None)
    if not p:
        raise ValueError("Pick a project before uploading files")
    root = Path(p["path"]).resolve()
    folder = (root / (p.get("uploadFolder") or "inbox")).resolve()
    if folder != root and root not in folder.parents:
        raise ValueError("Upload folder must be inside the project folder")
    folder.mkdir(parents=True, exist_ok=True)
    name = safe_filename(filename)
    target, n = folder / name, 2
    while target.exists():  # never overwrite: add -2, -3, ...
        target, n = folder / f"{Path(name).stem}-{n}{Path(name).suffix}", n + 1
    tmp = target.with_name(target.name + ".part")
    left = length
    with open(tmp, "wb") as f:
        while left > 0:
            chunk = stream.read(min(1 << 20, left))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    if left:
        tmp.unlink(missing_ok=True)
        raise ValueError("Upload was interrupted")
    tmp.replace(target)
    return {"name": target.name, "path": str(target.relative_to(root)), "size": length}


# ---------- live updates: Claude Code hooks tell Blip what each bot is doing ----------
# With "Live" on, ~/.claude/settings.json runs hook.py on each event (Blip adds and removes those entries,
# and nothing else). Events arrive at POST /api/hook. They make the page update at once (GET /api/live is an
# event stream), show what a bot is doing right now, and turn permission prompts into asks on the page:
# a background bot's ask is held until you answer it in Blip; a terminal bot's ask is only shown.
HOOK_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Notification",
               "Stop", "StopFailure", "SubagentStart", "SubagentStop", "SessionEnd", "PermissionDenied", "PreCompact",
               "PermissionRequest"]
HOOK_SCRIPT = HERE / "hook.py"
ASK_HOLD = float(os.environ.get("BLIP_ASK_HOLD", "590"))  # under the hook's 600 s limit, then Claude Code asks as usual
LIVE_COND = threading.Condition()
LIVE = {}       # session id -> what the hooks last said about it
ASKS = {}       # ask id -> a permission request waiting for an answer
LIVE_VER = [0]  # bumped on every change; the event stream sends it
WATCHERS = [0]  # pages connected to the event stream: asks are only held while someone can answer them
LAST_LIVE = {}  # the last `claude agents` list, so a hook doesn't have to wait for a fresh one
STEPS_KEPT = 40  # the latest steps a bot took, for its chat panel
BUSY_EVENTS = {"UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "SubagentStart", "SubagentStop"}


def _bump():  # call with LIVE_COND held
    LIVE_VER[0] += 1
    LIVE_COND.notify_all()


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def tool_phrase(tool, inp):
    """A few words on what a tool call does, for the line under a working bot."""
    inp = inp if isinstance(inp, dict) else {}
    name = Path(str(inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or "")).name
    if tool == "Read":
        return f"reading {name}" if name else "reading"
    if tool in ("Edit", "MultiEdit", "NotebookEdit"):
        return f"editing {name}" if name else "editing"
    if tool == "Write":
        return f"writing {name}" if name else "writing"
    if tool == "Bash":
        return "running " + _clip((str(inp.get("command") or "").strip().splitlines() or [""])[0], 48)
    if tool == "Grep":
        return "searching for “" + _clip(inp.get("pattern"), 30) + "”"
    if tool == "Glob":
        return "looking for files"
    if tool == "WebFetch":
        return "reading " + (urlparse(str(inp.get("url") or "")).hostname or "a web page")
    if tool == "WebSearch":
        return "searching the web for “" + _clip(inp.get("query"), 30) + "”"
    if tool in ("Agent", "Task"):
        return "asking a helper: " + _clip(inp.get("description"), 40)
    if tool in ("TodoWrite", "TaskCreate", "TaskUpdate"):
        return "planning its steps"
    if tool.startswith("mcp__"):
        return "using " + tool.split("__")[1]
    return "using " + tool


def ask_view(tool, inp, cwd, sid=None):
    """What a permission request wants, in plain words: a verb, the target, and the details to check."""
    inp = inp if isinstance(inp, dict) else {}
    path = str(inp.get("file_path") or inp.get("notebook_path") or "")
    rel = path
    try:
        rel = str(Path(path).relative_to(cwd)) if path and cwd else path
    except ValueError:
        rel = shorten(path)
    if tool == "Bash":
        return {"verb": "Run", "target": _clip(inp.get("command"), 160), "detail": str(inp.get("command") or "")[:2000],
                "why": _clip(inp.get("description"), 120), "kind": "command"}
    if tool in ("Edit", "MultiEdit"):
        edits = inp.get("edits") if tool == "MultiEdit" else [inp]
        diff = [{"old": str(e.get("old_string") or "")[:1200], "new": str(e.get("new_string") or "")[:1200]}
                for e in (edits or [])[:4] if isinstance(e, dict)]
        return {"verb": "Edit", "target": rel, "diff": diff, "kind": "edit"}
    if tool == "Write":
        return {"verb": "Write", "target": rel, "detail": str(inp.get("content") or "")[:2000], "kind": "write",
                "new": not (path and Path(path).exists())}
    if tool == "WebFetch":
        return {"verb": "Open", "target": _clip(inp.get("url"), 160), "why": _clip(inp.get("prompt"), 120), "kind": "web"}
    if tool == "WebSearch":
        return {"verb": "Search the web for", "target": _clip(inp.get("query"), 160), "kind": "web"}
    if tool == "ExitPlanMode":  # plan mode: it shows its plan and waits for an OK before it changes anything
        plan, f = str(inp.get("plan") or ""), Path(str(inp.get("planFilePath") or ""))
        plans = CLAUDE_HOME / "plans"
        if not inp.get("planFilePath") and sid and re.fullmatch(r"[\w-]+", sid):  # newer CLIs send it empty
            found = sorted(plans.glob(f"*{sid}*.md"), key=lambda x: x.stat().st_mtime)
            f = found[-1] if found else f
        try:  # the plan file is the newest version (only read from Claude Code's own plans folder)
            if f.parent.resolve() == (CLAUDE_HOME / "plans").resolve() and f.suffix == ".md":
                plan = f.read_text(errors="replace")
        except OSError:
            pass
        return {"verb": "Approve", "target": "its plan", "plan": plan[:8000], "kind": "plan"}
    detail = json.dumps(inp, indent=1)[:2000] if inp else ""
    return {"verb": "Use", "target": tool.replace("mcp__", "").replace("__", " → "), "detail": detail, "kind": "tool"}


def _public_ask(a):
    return {k: a.get(k) for k in ("id", "sid", "tool", "what", "at", "where", "always", "until")}


def live_kind(sid):
    """background / interactive / None, from the last bot list (or a fresh one if the session is new)."""
    if sid not in LAST_LIVE:
        LAST_LIVE.update(live_sessions())
    return (LAST_LIVE.get(sid) or {}).get("kind")


def hook_event(data):
    if data.get("blip_guard"):
        return key_guard(data)
    sid = str(data.get("session_id") or "")
    ev = str(data.get("hook_event_name") or "")
    if not UUID_RE.fullmatch(sid) or ev not in HOOK_EVENTS or is_master(data.get("cwd")):
        return {}
    now = int(time.time() * 1000)
    tool, inp = str(data.get("tool_name") or ""), data.get("tool_input")
    with LIVE_COND:
        cur = LIVE.setdefault(sid, {"helpers": 0})
        cur.update(at=now, event=ev, cwd=str(data.get("cwd") or ""))
        if data.get("permission_mode"):
            cur["mode"] = str(data["permission_mode"])
        if ev != "PermissionRequest":  # anything else from the bot means a prompt shown in its terminal was answered
            for k in [k for k, a in ASKS.items() if a["sid"] == sid and a["where"] != "blip"]:
                ASKS.pop(k)
        if ev in BUSY_EVENTS:
            cur["busy"] = True
            cur.pop("finished", None), cur.pop("error", None)
        if ev == "UserPromptSubmit":
            cur["doing"] = "thinking"
            cur["steps"] = [{"t": now, "doing": "got a new message", "ok": True, "id": ""}]
            cur.pop("blocked", None)
        elif ev == "PermissionDenied":  # auto mode said no by itself: show what, and why
            cur["blocked"] = {**ask_view(tool, inp, data.get("cwd")), "reason": _clip(data.get("reason"), 240), "at": now}
        elif ev == "PreToolUse":
            cur["doing"] = tool_phrase(tool, inp)
            steps = cur.setdefault("steps", [])
            steps.append({"t": now, "doing": cur["doing"], "id": str(data.get("tool_use_id") or "")})
            del steps[:-STEPS_KEPT]
        elif ev in ("PostToolUse", "PostToolUseFailure"):
            step = next((x for x in reversed(cur.get("steps") or []) if x["id"] and x["id"] == data.get("tool_use_id")), None)
            if step:
                step["ok"] = ev == "PostToolUse"
                if data.get("duration_ms"):
                    step["ms"] = int(data["duration_ms"])
        elif ev == "SubagentStart":
            cur["helpers"] += 1
        elif ev == "SubagentStop":
            cur["helpers"] = max(0, cur["helpers"] - 1)
        elif ev in ("Stop", "StopFailure"):
            cur.update(busy=False, doing="", helpers=0, finished=now, last=_clip(data.get("last_assistant_message"), 240))
            if ev == "StopFailure":
                cur["error"] = str(data.get("error") or "unknown")
        elif ev == "SessionStart":
            cur.update(busy=False, doing="", helpers=0)
        elif ev == "PreCompact":  # its memory window is full: Claude Code sums up the older part of the chat
            cur["doing"] = "summing up its memory"
            cur.setdefault("steps", []).append({"t": now, "doing": "summed up its memory to make room", "ok": True, "id": "",
                                                "memory": True})
        elif ev == "SessionEnd":
            LIVE.pop(sid, None)
            for k in [k for k, a in ASKS.items() if a["sid"] == sid]:
                ASKS.pop(k)["_done"].set()
        elif ev == "Notification" and data.get("notification_type") == "permission_prompt" \
                and not any(a["sid"] == sid for a in ASKS.values()):
            ASKS[uuid.uuid4().hex[:12]] = {"id": "", "sid": sid, "tool": "", "at": now, "always": False,
                                           "where": "terminal" if LAST_LIVE.get(sid, {}).get("kind") == "interactive" else "elsewhere",
                                           "what": {"verb": "", "target": _clip(data.get("message"), 160), "kind": "tool"},
                                           "_done": threading.Event()}
            for k, a in ASKS.items():
                a["id"] = k
        _bump()
    if ev == "PermissionRequest":
        return hold_ask(sid, tool, inp, data)
    return {}


def hold_ask(sid, tool, inp, data):
    """Show the request on the page. For a background bot, wait for the answer there (nobody sees its prompt)."""
    kind = live_kind(sid)
    with LIVE_COND:
        watched = WATCHERS[0] > 0
    hold = kind == "background" and watched
    suggest = [s for s in (data.get("permission_suggestions") or []) if isinstance(s, dict)]
    aid = uuid.uuid4().hex[:12]
    ask = {"id": aid, "sid": sid, "tool": tool, "what": ask_view(tool, inp, data.get("cwd"), sid),
           "at": int(time.time() * 1000), "where": "blip" if hold else "terminal" if kind == "interactive" else "elsewhere",
           "until": int(time.time() * 1000 + ASK_HOLD * 1000) if hold else 0,
           "always": bool(suggest),
           "_suggest": suggest, "_done": threading.Event(), "_decision": None}
    with LIVE_COND:
        if not hold:  # one terminal ask per bot: the newest
            for k in [k for k, a in ASKS.items() if a["sid"] == sid and a["where"] != "blip"]:
                ASKS.pop(k)
        ASKS[aid] = ask
        _bump()
    if not hold:
        return {}
    ask["_done"].wait(ASK_HOLD)
    with LIVE_COND:
        ASKS.pop(aid, None)
        _bump()
    d = ask["_decision"]
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": d}} if d else {}


def dismiss_block(sid):
    with LIVE_COND:
        (LIVE.get(sid) or {}).pop("blocked", None)
        _bump()
    return "OK"


def answer_ask(data):
    aid = str(data.get("id") or "")
    choice = data.get("choice")
    with LIVE_COND:
        ask = ASKS.get(aid)
        if not ask:
            raise ValueError("That question was already answered, or the bot stopped waiting.")
        if ask["where"] != "blip":
            raise ValueError("This bot is open in a terminal: answer it there." if ask["where"] == "terminal"
                             else "Blip can't answer this one: it isn't running in the background. Open it in a terminal.")
        if choice == "allow":
            ask["_decision"] = {"behavior": "allow"}
        elif choice == "always":
            ask["_decision"] = {"behavior": "allow", **({"updatedPermissions": ask["_suggest"]} if ask["_suggest"] else {})}
        elif choice == "deny":
            msg = str(data.get("message") or "").strip()
            ask["_decision"] = {"behavior": "deny", "message": msg[:4000] or "The user said no (from the Blip dashboard)."}
        else:
            raise ValueError("Answer allow, always or deny")
        ASKS.pop(aid)
        ask["_done"].set()
        _bump()
    return {"allow": "Allowed", "always": "Allowed, and it won't ask again for this", "deny": "Told it no"}[choice]


def release_asks(sid):
    """Stop holding a bot's asks without answering, so its own prompt shows (e.g. when you open its terminal)."""
    with LIVE_COND:
        for k in [k for k, a in ASKS.items() if a["sid"] == sid]:
            ASKS.pop(k)["_done"].set()
        _bump()


def held_ask(sid):
    with LIVE_COND:
        return next((a for a in ASKS.values() if a["sid"] == sid and a["where"] == "blip"), None)


def apply_live(bots_by_id, live):
    """Fold what the hooks said into the bot list: activity, asks, and a fresher state than `claude agents`."""
    now = int(time.time() * 1000)
    with LIVE_COND:
        LAST_LIVE.clear()
        LAST_LIVE.update(live)
        for sid, cur in list(LIVE.items()):
            if now - cur["at"] > 6 * 3600 * 1000:
                LIVE.pop(sid)
                continue
            b = bots_by_id.get(sid)
            if not b:
                continue
            b["now"] = {k: [dict(x) for x in cur[k]] if k == "steps" else cur[k]  # a copy: hooks keep changing it
                        for k in ("doing", "helpers", "finished", "last", "error", "at", "mode", "blocked", "steps")
                        if cur.get(k) is not None}
            if b["state"] == "working" and cur.get("busy") is False and now - cur["at"] < 120000:
                b["state"] = "done" if (b.get("live") or {}).get("kind") == "background" else "awake"
            elif cur.get("busy") and now - cur["at"] < 120000 and b["state"] != "needs-you" and (b.get("live") or b["state"] == "sleeping"):
                b["state"] = "working"
        for a in ASKS.values():
            if now - a["at"] > 3600 * 1000 and a["where"] != "blip":
                continue
            b = bots_by_id.get(a["sid"])
            if b:
                b["state"] = "needs-you"
                b["ask"] = _public_ask(a)


def hooks_file():
    return CLAUDE_HOME / "settings.json"


def _settings_strict(f):
    """The user's settings, or None if the file can't be read as a JSON object (then Blip leaves it alone)."""
    if not f.exists():
        return {}
    try:
        s = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    return s if isinstance(s, dict) else None


def hook_command():
    # "|| true": if Blip's folder is moved or deleted, a missing script must never block a bot
    # (Claude Code reads exit code 2 from a hook as "block this").
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(HOOK_SCRIPT))} {PORT} 2>/dev/null || true"


def guard_command():
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(HOOK_SCRIPT))} {PORT} guard 2>/dev/null || true"


GUARD_MATCHER = "mcp__.*|WebFetch|WebSearch"


def _ours(h):
    c = str((h or {}).get("command") or "") if isinstance(h, dict) else ""
    return "hook.py" in c and "blip" in c.lower()


def hooks_status():
    f = hooks_file()
    s = _settings_strict(f)
    hooks = (s or {}).get("hooks") or {}
    hooks = hooks if isinstance(hooks, dict) else {}
    mine = [(ev, h) for ev, groups in hooks.items() if isinstance(groups, list)
            for g in groups if isinstance(g, dict) for h in (g.get("hooks") or []) if _ours(h)]
    have = {ev for ev, _ in mine}
    stale = any(h.get("command") not in (hook_command(), guard_command()) for _, h in mine)  # Blip moved, or another port
    guarded = any(ev == "PreToolUse" and h.get("command") == guard_command() for ev, h in mine)
    stale = stale or (bool(mine) and not guarded)  # turned on before keys existed: turn on again to add the guard
    with LIVE_COND:
        seen = max((c["at"] for c in LIVE.values()), default=0)
        watchers = WATCHERS[0]
    return {"on": have >= set(HOOK_EVENTS) and not stale, "partial": bool(have) and not (have >= set(HOOK_EVENTS) and not stale),
            "stale": stale,
            "file": shorten(str(f)), "broken": s is None, "disabled": bool((s or {}).get("disableAllHooks")),
            "seen": seen, "events": HOOK_EVENTS, "watchers": watchers}


def _strip_ours(s):
    hooks = s.get("hooks") if isinstance(s.get("hooks"), dict) else {}
    for ev in list(hooks):
        groups = hooks[ev] if isinstance(hooks[ev], list) else []
        keep = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                g = {**g, "hooks": [h for h in g["hooks"] if not _ours(h)]}
                if not g["hooks"]:
                    continue
            keep.append(g)
        if keep:
            hooks[ev] = keep
        else:
            hooks.pop(ev)
    if hooks:
        s["hooks"] = hooks
    else:
        s.pop("hooks", None)
    return s


def hooks_set(on):
    f = hooks_file()
    s = _settings_strict(f)
    if s is None:
        raise ValueError(f"{shorten(str(f))} isn't valid JSON, so Blip won't touch it. Fix it first.")
    backup = f.with_name("settings.json.blip-backup")
    if f.exists() and not backup.exists():
        shutil.copy2(f, backup)
    s = _strip_ours(s)
    if on:
        hooks = s.setdefault("hooks", {})
        cmd = hook_command()
        for ev in HOOK_EVENTS:
            h = {"type": "command", "command": cmd, "timeout": 600} if ev == "PermissionRequest" else \
                {"type": "command", "command": cmd, "async": True, "timeout": 10}
            hooks.setdefault(ev, []).append({"hooks": [h]})
        hooks["PreToolUse"].append({"matcher": GUARD_MATCHER,
                                    "hooks": [{"type": "command", "command": guard_command(), "timeout": 10}]})
    write_json(f, s)
    return "Live updates on. New and resumed bots report to Blip." if on else "Live updates off."


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local_host(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("localhost", "127.0.0.1")

    def do_GET(self):
        if not self._local_host():
            return self._send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/bots":
            cfg = load_config()
            bots, projects = all_bots(cfg)
            return self._send(200, {"bots": bots, "projects": projects, "leads": leads_summary(cfg, projects), "activity": activity(bots),
                                    "universal": universal_view(cfg, bots),
                                    "keyCatalog": key_catalog(cfg),
                                    "flows": [flow_view(w) for w in cfg.get("workflows") or []],
                                    "home": str(HOME), "platform": sys.platform, "now": int(time.time() * 1000)})
        if url.path == "/api/connections":
            fresh = (parse_qs(url.query).get("fresh") or [""])[0] == "1"
            return self._send(200, connections_view(load_config(), fresh))
        if url.path == "/api/master":
            key = (parse_qs(url.query).get("project") or ["master"])[0]
            cfg = load_config()
            if key != "master" and not any(p["id"] == key for p in cfg["projects"]):
                return self._send(404, {"error": "unknown project"})
            return self._send(200, lead_view(key, cfg))
        if url.path == "/api/hooks":
            return self._send(200, hooks_status())
        if url.path == "/api/live":
            return self._stream()
        if url.path == "/api/suggest":
            return self._send(200, {"suggestions": suggestions(load_config())})
        if url.path in ("/api/context", "/api/context-file", "/api/knows", "/api/memory", "/api/change"):
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/api/context":
                    return self._send(200, context_view(q.get("project", "")))
                if url.path == "/api/memory":
                    return self._send(200, memory_notes(q.get("dir", "")))
                if url.path == "/api/context-file":
                    return self._send(200, {"text": context_file(q.get("project", ""), q.get("path", ""))})
                if url.path == "/api/change":
                    return self._send(200, file_change(q.get("id", ""), q.get("path", "")))
                return self._send(200, knows(q.get("id", "")))
            except ValueError as e:
                return self._send(404, {"error": str(e)})
        if url.path == "/api/transcript":
            sid = (parse_qs(url.query).get("id") or [""])[0]
            msgs, version = transcript(sid)
            return self._send(200, {"messages": msgs, "version": version})
        self._send(404, {"error": "not found"})

    def _stream(self):
        """Server-sent events: one line each time the hooks change something, so the page reloads at once."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        ver = None
        with LIVE_COND:
            WATCHERS[0] += 1
        try:
            while True:
                with LIVE_COND:
                    LIVE_COND.wait_for(lambda: LIVE_VER[0] != ver, timeout=20)
                    changed, ver = LIVE_VER[0] != ver, LIVE_VER[0]
                self.wfile.write(f"data: {ver}\n\n".encode() if changed else b": still here\n\n")
                self.wfile.flush()
        except OSError:
            return
        finally:
            with LIVE_COND:
                WATCHERS[0] -= 1

    def do_POST(self):
        # The custom header plus the localhost check stop other websites from triggering actions.
        if not self._local_host() or self.headers.get("X-Blip") != "1":
            return self._send(403, {"error": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if self.path == "/api/upload":
                name = unquote(self.headers.get("X-Filename") or "file")
                return self._send(200, {"ok": True, "output": save_upload(self.headers.get("X-Project"), name, length, self.rfile)})
            data = json.loads(self.rfile.read(length) or "{}")
            if self.path == "/api/hook":  # from hook.py; a permission request waits here for its answer
                return self._send(200, {"ok": True, "output": hook_event(data) if isinstance(data, dict) else {}})
            self._send(200, {"ok": True, "output": act(self.path.removeprefix("/api/"), data)})
        except Exception as e:  # report every failure to the page
            self._send(400, {"ok": False, "error": str(e)})


def main():
    url = f"http://localhost:{PORT}"
    if not shutil.which("claude") and not Path(CLAUDE).exists():
        print("Warning: the `claude` command was not found. Install Claude Code first: https://claude.com/claude-code")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        server.daemon_threads = True  # event streams and held asks must not keep Blip from quitting
    except OSError:
        print(f"Blip is already running at {url}")
        if "--open" in sys.argv:
            webbrowser.open(url)
        return
    print(f"Blip running at {url}  (Ctrl+C to stop)\nSettings: {CONFIG_FILE}")
    threading.Thread(target=flow_engine, daemon=True).start()
    if "--open" in sys.argv:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
