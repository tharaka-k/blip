#!/usr/bin/env python3
"""Claude Code hook for Blip: passes one event to the dashboard, and for a permission request waits for its answer.

Claude Code runs this with the event as JSON on stdin (see "Live updates" in README.md). It never fails a
session: if Blip isn't running, or anything goes wrong, it exits quietly and Claude Code carries on as usual.
Usage (written into settings.json by Blip):  python3 hook.py <port> [guard]
"guard" is the PreToolUse check for web lookups and connections: Blip answers whether this bot holds that key.
"""
import json
import sys
import urllib.request


def main():
    port = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].isdigit() else "8787"
    guard = len(sys.argv) > 2 and sys.argv[2] == "guard"
    try:
        data = sys.stdin.read()
        event = json.loads(data).get("hook_event_name", "")
        if guard:
            data = json.dumps({**json.loads(data), "blip_guard": True})
    except Exception:
        return
    asks = event == "PermissionRequest"  # the only event that waits for an answer from the page
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/hook", data=data.encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Blip": "1", "Host": f"localhost:{port}"})
    try:
        with urllib.request.urlopen(req, timeout=600 if asks else 5 if guard else 3) as r:
            out = json.loads(r.read() or b"{}").get("output")
    except Exception:
        return
    if (asks or guard) and isinstance(out, dict) and out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
