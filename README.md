# agyd

Zero-dependency terminal TUI & CLI controller for **mm4 Antigravity Desktop**, 100% synced in real time with **Antigravity Desktop App** and **Larum iOS**.

All conversations, transcripts, Git diffs, artifacts, and `PreToolUse` approvals live strictly on `mm4` (via Larum Hub `/api/v1/agy/...` -> Desktop Sidecar) — zero duplicate stores or separate CLI history.

## Quick Start

```bash
# 1. On mm4 directly (connects to local http://127.0.0.1:8780 automatically, zero config)
agyd

# 2. From wsl / mm1 / pk4 (recommended: run on mm4 over SSH — no hardcoded IP or remote config)
ssh -t mm4 agyd
# or: ssh mm4 -> agyd

# 3. Optional: direct remote Hub mode over Tailscale (persists to ~/.config/agyd/config.json, 0600)
agyd config --set-url http://<mm4-tailscale-ip>:8780 --set-token <your-larum-token>
agyd doctor
agyd
```

## Commands

- `agyd` — Launch full-screen split-pane Curses TUI (Sidebar + Chat + Steps + Approval Dock + Modals)
- `agyd ls [--archived]` — List `mm4` Desktop AGY conversations
- `agyd chat [index_or_id]` — Scrollback-friendly inline REPL (defaults to latest conversation)
- `agyd new [-p project] [-m model] "<prompt>"` — Create a new Desktop AGY conversation on `mm4`
- `agyd diff [index_or_id]` — Colorized Git diff from the conversation's `mm4` workspace
- `agyd doctor` — Verify `mm4` Hub, Desktop Sidecar, and Hooks health
- `agyd config --set-url ... --set-token ...` — Manage host-local connection config

## TUI Shortcuts & Slash Commands

- `Tab`: switch focus between Input Box and Conversation Sidebar (`Ctrl-B` toggles sidebar)
- `Ctrl-Y` / `/approve` / `/ask`: open pending `PreToolUse` approval or `ask_question` choice modal
- `Ctrl-A` / `/artifacts`: browse & preview Markdown plans/artifacts + one-key `Proceed` approval
- `Ctrl-D` / `/diff`: open colorized Git diff viewer
- `Ctrl-O` / `/model`: pick reasoning model
- `Ctrl-N` / `/new`: create a new Desktop AGY conversation
- `/`: open interactive slash-command palette (`/plan`, `/grill-me`, `/compact`, `/goal`, `/boost`, `/learn`, `/thought`, `/rename`, `/pin`, `/archive`, `/delete`)
- `PgUp` / `PgDn` / `End`: scroll chat history
- `Ctrl-Q` / `/q`: quit
