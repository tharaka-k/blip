# Blip

A general, installable local dashboard for Claude Code sessions ("bots"), grouped by project. See README.md for what users see. Keep it free of anything specific to one person: user data belongs in the settings file, never in the code.

- `server.py`: Python standard library only (3.9+), listening on 127.0.0.1:8787. It reads `~/.claude/projects/*/*.jsonl` plus `claude agents --json --all`. POST actions: upload (raw file body with X-Project and X-Filename headers; saved in the project's `uploadFolder`, never overwrites, never leaves the project folder), new, message, terminal, stop, logs, assign, bot-name, project-save, project-delete, project-terminal, open, ask, master-new. GET: /api/bots, /api/suggest, /api/transcript, /api/master.
- Master bot ("Ask Blip"): `ask_master` runs `claude -p` in `$BLIP_HOME/master` with `--tools Read,Grep,Glob --permission-mode dontAsk --strict-mcp-config`, after writing `bots.md` there. Its sessions are hidden from the bot list (`is_master`). It suggests actions as `[[tell ID | text]]`, `[[stop ID | why]]`, `[[start PROJECT | task]]` lines; the page turns them into buttons. Keep it read-only.
- Pages: `#/` (intro + project blocks + the void with the ask box), `#/p/<id>` (project), `#/ask` (master conversation). Style follows a dark "aurora" look with a starfield behind the master bot.
- Settings: `~/.config/blip/config.json` (`$BLIP_HOME`) with `projects` (including `links`, `uploadFolder`, `tasks`), `sessions` (session→project moves) and `bots` (custom names).
- `index.html`: the whole UI. Bot characters are CSS-only (`avatar()`; shape, colour, rhythm and name are seeded from the session ID).
- `blip` is the launcher and `install.sh` the installer (symlinks `blip` into ~/.local/bin).
- Restart after changing server.py: `pkill -f '^python3 .*blip/server.py'` then `blip`. Don't use a pattern that also matches your own shell command.
- Security: POST requests need the `X-Blip: 1` header and a localhost Host header. `open` only allows http(s) URLs or paths inside project folders. Never bind to 0.0.0.0.
- Screenshots in `docs/` are made with sample data, never real sessions: run a second server with `HOME`, `BLIP_HOME` and `BLIP_PORT` pointed at a fake home, and `BLIP_CLAUDE` at a fake `claude` that prints sample `agents --json` output.
