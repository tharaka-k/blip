# Setting up Blip on a computer

Takes about 5 minutes.

## 1. Install Claude Code and sign in

Blip only shows and controls Claude Code, so Claude Code must work first.

- Install it: https://claude.com/claude-code
- Open a terminal, run `claude`, and sign in.
- Check it works: `claude --version` prints a version number.

## 2. Check Python

Blip needs Python 3.9 or newer, with no extra packages.

```bash
python3 --version
```

- **Linux:** usually already installed. If not: `sudo apt install python3`
- **macOS:** if it's missing, running the command offers to install the developer tools. Say yes.
- **Windows:** install from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"**.

## 3. Put Blip in your home folder

Unzip `blip.zip` so you have a folder called `blip` in your home folder:

```bash
cd ~
unzip ~/Downloads/blip.zip      # change the path if the zip is somewhere else
```

You now have `~/blip`. (On Windows: right-click the zip → **Extract All** → choose `C:\Users\<you>\`.)

## 4. Install the `blip` command

**Linux / macOS:**

```bash
cd ~/blip
./install.sh
```

If it says to add `~/.local/bin` to your PATH, run this once, then open a new terminal:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc     # macOS: use ~/.zshrc instead
```

**Windows:** nothing to install. Double-click `blip.cmd` in the `blip` folder.

## 5. Open Blip

```bash
blip
```

Your browser opens **http://localhost:8787**.

- The first screen lists folders where you already used Claude on **this** computer. Click **Make it a project** on the ones you want, or **Create a project**.
- Each project gets a folder. New bots for that project start in it.

## Good to know

- **Each computer has its own Blip.** Blip shows the Claude Code sessions saved on the computer it runs on. Sessions from your other laptop don't appear here.
- **Projects are saved per computer** in `~/.config/blip/config.json`. To copy your projects across, copy that file too, but check the folders in it exist on the new computer (or fix them with **Edit project**).
- **Opening sessions in a terminal** uses the terminal app the computer has (GNOME Terminal, Konsole, macOS Terminal, Windows cmd, and others).
- **Stop Blip:** close the browser tab. The small server keeps running quietly in the background. To stop it completely: `pkill -f blip/server.py` (Linux/macOS), or close the "Blip" window (Windows).
- **Update Blip:** replace the `blip` folder with the new version. Your projects stay in `~/.config/blip`.

## If something goes wrong

| Problem | Fix |
|---|---|
| `blip: command not found` | Open a new terminal, or run `~/blip/blip` directly. See the PATH step in section 4. |
| The browser says "refused to connect" | Run `blip` again, which restarts it. |
| No sessions show up | Use Claude Code at least once on this computer: `cd` into a folder, run `claude`, send a message. |
| "No terminal app found" | Install a terminal app, or open the session yourself: `cd <folder>` then `claude --resume`. |
| Port 8787 is already used | Start Blip on another port: `BLIP_PORT=8790 blip` |
