#!/usr/bin/env bash
# Install Blip for the current user (Linux / macOS). Nothing is installed system-wide.
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$HOME/.local/bin"

command -v python3 >/dev/null || { echo "Python 3 is required (3.9 or newer)."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9 or newer is required."; exit 1; }
command -v claude >/dev/null || echo "Note: the 'claude' command was not found. Install Claude Code first: https://claude.com/claude-code"

chmod +x "$DIR/blip" "$DIR/server.py"
mkdir -p "$BIN"
ln -sf "$DIR/blip" "$BIN/blip"
echo "Installed: $BIN/blip"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Add this to your shell profile so 'blip' works everywhere:  export PATH=\"\$HOME/.local/bin:\$PATH\"";; esac
echo "Run 'blip' to open the dashboard."
