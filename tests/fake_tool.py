#!/usr/bin/env python3
"""Stand-in for gnome-terminal, xdg-open and the browser: records the call, opens nothing.
Exits with $FAKE_STATE_DIR/tool_exit.json[<tool name>] if set (to simulate a broken terminal)."""
import json
import os
import sys
from pathlib import Path

state_dir = Path(os.environ["FAKE_STATE_DIR"])
tool = Path(sys.argv[0]).name
with open(state_dir / "calls.jsonl", "a") as f:
    f.write(json.dumps({"tool": tool, "argv": sys.argv[1:], "cwd": os.getcwd(),
                        "gnome_screen": os.environ.get("GNOME_TERMINAL_SCREEN")}) + "\n")
codes = state_dir / "tool_exit.json"
code = json.loads(codes.read_text()).get(tool, 0) if codes.exists() else 0
if code:
    print(f"# Error creating terminal: simulated failure of {tool}", file=sys.stderr)
sys.exit(code)
