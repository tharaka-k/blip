# Blip

*A bot dashboard for Claude Code*

Blip is a small dashboard for people who use [Claude Code](https://claude.com/claude-code) for many different kinds of work.
It shows every Claude Code session as a little **bot**, sorted into your **projects**, so you can see what is running, what is finished and what needs you, and jump straight into any of them.

- **Projects:** one page per kind of work (for example "School papers", "Website", "Trading"), each with its own folder, colour, quick links and team of bots. A project page shows one thing at a time: one line saying what the project is (with a two-week activity strip next to it: point at a day to see how many replies, bots and tokens), its lead bot holding the project's name board, then tabs for **Bots**, **Ask** the lead, **Workflows** and **Context**. Bots stand in lanes (Needs you, Working, Done, Earlier) with their names below; point at one to see what it's doing and its buttons.
- **Bots:** every session gets a floating 3D character with its own shape, colour, name and personality. Its mood shows its status: working, needs you, done, open or sleeping.
- **Start work:** type a job, pick a project and press **Start bot**. It runs in the background in that project's folder. Two small pickers set how careful it is (✋ ask me first, ⚡ auto, ✏️ edits OK, 🗺 plan only) and which model it uses; Blip remembers your last choice.
- **Try another way:** ⑂ in a bot's chat starts a copy that remembers the whole conversation and goes a different way. The original stays as it is.
- **Hand over files:** drag files onto the job box (or click 📎). They're saved in the project's upload folder and the bot is told exactly which files to use.
- **Quick tasks:** one-click task buttons per project for the jobs you give often. Set them in **Edit project**.
- **Context:** a picture of a bot's head. What orbits inside goes into every bot of the project: its notes (CLAUDE.md), its memory, and the links you share. Links on the "only you" shelf stay private: drag them in or out. **＋ Teach** adds a line every bot reads. Below, chips show where bots can go (📂 extra folders, ⛔ blocked paths, ✓ past approvals); Blip shows the change before it saves it to the project's Claude settings. In a bot's chat, 🧠 pops up that bot's mind: the job it was given and how full its memory is, the bot with what it knew at start around it (click 🧠 Memory to see its memory) and every file it touched as a star (bright = changed, faint dust = its own scratch files), then two numbers, files changed and files looked at (click to list them), and whether it stayed in its folder. Click a changed file to see what the bot changed in it, line by line, and **↶ put back** the version from before (after one more click; the version you had is kept in `~/.config/blip/undo`).
- **Chat:** click a bot to read the conversation and send the next message, or open it in a terminal. Quick replies (👍 Go ahead, 🔁 Try again, 📋 Sum up, ✅ Run the tests) fill the box in one tap. The 🗑 button deletes a bot for good: its chat history and everything Claude Code keeps for it on your computer (files it made in your project stay). Blip asks first, and won't delete a bot that is working, open in a terminal or in a running workflow; from a workflow that isn't running it is taken out, with its arrows.
- **Ask Blip:** a white master bot on its own page. It can read every bot and every project folder, so you can ask "which bot made that PDF?" or "what needs me?". It also suggests jobs: tell a bot something, stop a bot, or start a new one. Each suggestion is a button, and nothing happens until you click it.
- **Workflows:** connect your bots on a canvas so they pass work to each other. Drag a project's bots in, draw arrows from **Start** to the first bot, between bots (loops are fine, like Coder ⇄ Tester) and from the bot that decides "done" to **🏁 Goal**. Start from a template (Coder ⇄ Tester, Coder ⇄ Reviewer, Planner → Coder ⇄ Tester, Writer ⇄ Editor) or build it yourself. Click an arrow to add context or instructions that travel with each hand-off (or links from the project's Context), a condition ("only if the reply contains FAIL"), or ✋ to check that hand-off yourself; it also shows everything that went through it. Press **Run**: each reply goes along its arrows until the deciding bot writes APPROVED, or a hand-off limit is reached. You can check each hand-off before it is sent.
- **Live:** press **Live** at the top and bots report to Blip the moment something happens (through Claude Code hooks):
  - a working bot shows what it's doing under its name, and its chat shows each step (failed ones in red, slow ones timed)
  - a permission question pops up at the bottom right: **Allow**, **Always**, **No**, or type what it should do instead (for background bots; a bot open in a terminal asks there, and the tray takes you to it)
  - a step blocked by auto mode, a memory window filling up, and memory being summed up show on the bot
  - the home page and the map show what each project's bots are doing right now
  - 🔔 desktop alerts when a bot needs you or finishes; the tab title counts the questions waiting
- **Map:** one picture of how everything connects: Blip in the middle, each project's lead bot around it, and each lead's bots around their lead. Point at a bot to see its name and what it is doing; click to open it.
- **Universal bots:** make a bot once (a name, a one-line role, instructions, a first job, a model and a mode) and start a copy of it in any project from the job box (🧬 Start from). Each copy works in its project's folder with the universal bot's instructions plus the details you add there. Edit the universal bot and every copy follows from its next message. 🧬 on any bot's chat turns that bot into a universal bot.
- **Keys:** choose what each bot may use: Chrome, web lookups, and each connection you have set up (Gmail, Calendar, Drive, GitHub, …). Each is **Off**, **Ask** (your OK every time) or **On**. Everything is off until you give it, except web lookups. Give keys from a bot's chat (🔑), when you start it (🔑 in the job box), or to a universal bot so every copy gets them. A project can set limits that beat any key a bot holds (Context tab). A bot that needs a key it doesn't have asks for it in its reply: **🔑 Give** (or **For 1 hour**) hands it over and tells it to go on. Keys can be given for an hour or until midnight, then they are taken back. Blip passes keys to Claude Code every time it starts or messages a bot; with Live on, bots started outside Blip follow the keys you set too, and a refusal shows among the bot's steps. Without the web key, `curl` and `wget` are refused too. Keys hold bots to your choices; they are not a sandbox. Blip keeps only the names, never passwords or tokens.
- **Find old work:** earlier sessions are kept under their project with search, instead of being lost in `claude --resume`.

![Blip home: one lead bot per project](docs/home.png)

| A project page with its lead bot | Chatting with a bot |
|---|---|
| ![Project page](docs/project.png) | ![A bot's chat page](docs/chat.png) |

![Live: a bot's steps as it works, and a permission question waiting in the tray](docs/live.png)

![Context: what every bot reads, links you share with bots, and where bots can go](docs/context.png)

![A workflow: a Coder and a Tester connected on the canvas](docs/workflow.png)

![The map: Blip, a lead bot per project, and each project's bots](docs/map.png)

![Universal bots: made once, copied into any project](docs/universal.png)

![Keys: what a bot may use, and what its project allows](docs/keys.png)

![Ask Blip: the white master bot suggests what to do next](docs/ask.png)

Everything runs on your own computer. Nothing is sent anywhere except what Claude Code itself does.

## Install

You need [Claude Code](https://claude.com/claude-code) (installed and signed in) and Python 3.9 or newer. No other packages.

```bash
git clone <this repository> ~/blip      # or unzip blip.zip into your home folder
cd ~/blip
./install.sh                             # adds the `blip` command
blip                                     # opens http://localhost:8787
```

**Windows:** double-click `blip.cmd`.

Step-by-step instructions for a new computer, with fixes for common problems, are in **[SETUP.md](SETUP.md)**.

**Removing Blip:** if you turned Live on, turn it off first (that takes Blip's hooks out of `~/.claude/settings.json`). If you forget, nothing breaks: the hooks just do nothing.

On first start Blip lists the folders where you already use Claude. Click **Make it a project** on the ones you want, or **Create a project**.

## Tips

- **Keep each kind of work in its own folder** and start Claude there. Claude then keeps that project's history and settings separate.
- Put a `CLAUDE.md` file in each project folder that describes the project (style, rules, important files). Every bot in that project reads it, and the dashboard shows a **Project notes** button for it.
- Sessions started in a folder that isn't a project appear under **Unsorted**. Open one and choose a project from the menu at the top of its chat to move it.
- Clicking a bot opens its chat as a page of its own: the conversation in the middle and, on wide screens, what it did on the right (what it was asked, the files it changed (click one to see the change), how much it read and ran, how full its memory window is). Back or Esc closes it.
- Click a bot's name at the top of its chat to rename it.

## Settings

Your projects, bot names and session moves are stored in `~/.config/blip/config.json` (or `$BLIP_HOME/config.json`). You can edit everything from the dashboard. You don't need to touch the file.

| Variable | Default | Meaning |
|---|---|---|
| `BLIP_PORT` | `8787` | Port for the dashboard |
| `BLIP_HOME` | `~/.config/blip` | Where settings are kept |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Where Claude Code keeps its sessions |
| `BLIP_CLAUDE` | the `claude` on your PATH | Use a different `claude` program (for testing) |

## How it works

`server.py` reads Claude Code's saved sessions (`~/.claude/projects/*/*.jsonl`) and the list of running sessions (`claude agents --json`). Its buttons run ordinary Claude Code commands:

| Button | Command |
|---|---|
| Start bot | `claude --bg -n <name> -- <task>` in the project folder |
| Send (chat) | `claude --bg --resume <session> -- <message>` |
| Terminal | `claude attach <id>` or `claude --resume <session>` in a new terminal window |
| Stop / Logs | `claude stop <id>` / `claude logs <id>` |
| ⑂ Try another way | `claude --bg --resume <session> --fork-session -n "<name> (another way)" -- <message>` |
| Live | Adds a hook (`hook.py`) to `~/.claude/settings.json` for each event Blip uses, and removes only its own entries when you turn it off. A copy of the file is kept first as `settings.json.blip-backup`. |
| Allow / No | The answer to the bot's `PermissionRequest` hook, which waits for it (up to about 10 minutes, then Claude Code asks as usual). Blip only holds a question while a Blip page is open. |
| Ask Blip | `claude -p` in `~/.config/blip/master`, with only the Read, Grep and Glob tools, no MCP servers, and read access to the session files and project folders. Before each question Blip writes a fresh `bots.md` list there. |

## Security

- The server only listens on `127.0.0.1`, so other devices can't reach it.
- Actions need a special request header and a `localhost` address, so other websites you visit can't trigger them.
- Quick links can only open web addresses or files inside your project folders.
- The master bot can only read. It can't run commands, edit files or use MCP servers (so it never sees trading or other connected tools). Its suggestions run only when you click them.
- With Live on, every Claude Code session on your computer sends its events (tool names, commands, file paths) to Blip on `127.0.0.1`. Nothing leaves your computer, and Blip keeps them only in memory. If Blip isn't running, the hook exits at once and the session carries on.
- Don't change it to listen on `0.0.0.0`. Anyone who can reach the page could start Claude sessions on your computer.

## Limits

- A session that is open in a terminal window can't take messages from the dashboard. Type in its terminal.
- Live updates reach bots started or resumed after you turn Live on. Blip can answer permission asks of background bots only; opening a bot's terminal hands its ask back to that terminal.
- A bot that is still working can't take a new message until it's done. Open it in a terminal instead.
- Opening sessions in a terminal is supported for GNOME Terminal, Konsole, Xfce Terminal, kitty, Alacritty, xterm, macOS Terminal and Windows `cmd`.

## Name and trademarks

Blip is an independent project. It is not made by, endorsed by or affiliated with Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic, used here only to say what Blip works with.

## License

MIT. See [LICENSE](LICENSE).
