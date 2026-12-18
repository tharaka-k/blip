#!/usr/bin/env python3
"""A stand-in for the `claude` command, used by the tests. It never talks to a model.

It records every call in $FAKE_STATE_DIR/calls.jsonl and answers from $FAKE_STATE_DIR/state.json:
  agents       list printed by `claude agents --json --all`
  responses    {"<first arg>": {"out": "...", "code": 0}} to override an answer
  master_reply text the master bot (`claude -p`) answers with
"""
import json
import os
import sys
import time
from pathlib import Path

state_dir = Path(os.environ["FAKE_STATE_DIR"])
state_file = state_dir / "state.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {}
args = sys.argv[1:]
with open(state_dir / "calls.jsonl", "a") as f:
    f.write(json.dumps({"tool": "claude", "argv": args, "cwd": os.getcwd()}) + "\n")

first = args[0] if args else ""
override = (state.get("responses") or {}).get(first)
if override:
    time.sleep(override.get("delay", 0))
    print(override.get("out", ""))
    sys.exit(override.get("code", 0))

if first == "agents":
    print(json.dumps(state.get("agents", [])))
elif first == "stop":
    state["agents"] = [a for a in state.get("agents", []) if a.get("id") != args[1]]
    state_file.write_text(json.dumps(state))
    print("Stopped " + args[1])
elif first == "rm":
    state["agents"] = [a for a in state.get("agents", []) if a.get("id") != args[1]]
    state_file.write_text(json.dumps(state))
    print("Removed " + args[1])
elif first == "logs":
    print("log line for " + args[1])
elif first == "--bg" and state.get("simulate_bg"):
    # Workflow tests: act like a background bot that answers at once. Replies come from bg_replies in order.
    sid = args[args.index("--session-id" if "--session-id" in args else "--resume") + 1]
    task = args[args.index("--") + 1]
    folder = Path(os.environ["HOME"]) / ".claude" / "projects" / os.getcwd().replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    replies = state.get("bg_replies") or []
    reply = replies.pop(0) if replies else "Did my part."
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(folder / f"{sid}.jsonl", "a") as f:
        for role, text in (("user", task), ("assistant", reply)):
            content = text if role == "user" else [{"type": "text", "text": text}]
            f.write(json.dumps({"type": role, "cwd": os.getcwd(), "timestamp": stamp,
                                "message": {"role": role, "content": content}}) + "\n")
    agents = [a for a in state.get("agents", []) if a.get("sessionId") != sid]
    agents.append({"sessionId": sid, "id": "bg-" + sid[:8], "kind": "background", "status": "idle", "state": "done",
                   "cwd": os.getcwd(), "name": args[args.index("-n") + 1] if "-n" in args else ""})
    state.update(agents=agents, bg_replies=replies)
    state_file.write_text(json.dumps(state))
    print("Started background session bg-" + sid[:8])
elif first == "--bg":
    # Like the real CLI: the new session is named only by a short id (the start of its session id).
    short = state.get("next_bg") or "bg-new"
    print("Started background session " + short)
    print(f"  claude attach {short}    open in this terminal\n  claude logs {short}      show recent output\n  claude stop {short}      stop this session")
elif first == "-p":
    # The master bot: write a transcript the way Claude Code does, then answer.
    sid = args[args.index("--session-id" if "--session-id" in args else "--resume") + 1]
    question = args[args.index("--") + 1]
    folder = Path(os.environ["HOME"]) / ".claude" / "projects" / os.getcwd().replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(folder / f"{sid}.jsonl", "a") as f:
        f.write(json.dumps({"type": "user", "cwd": os.getcwd(), "timestamp": stamp,
                            "message": {"role": "user", "content": question}}) + "\n")
        f.write(json.dumps({"type": "assistant", "cwd": os.getcwd(), "timestamp": stamp,
                            "message": {"role": "assistant", "content": [
                                {"type": "text", "text": state.get("master_reply", "Hi, I am Blip.")}]}}) + "\n")
    time.sleep(state.get("master_delay", 0))
else:
    print("fake claude: " + " ".join(args))
