# agyd

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-9ece6a.svg)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20(stdlib)-bb9af7.svg)](pyproject.toml)
[![Website](https://img.shields.io/badge/Pages-keithxc.github.io%2Fagyd-7dcfff.svg)](https://keithxc.github.io/agyd/)

**Zero-dependency, Neovim-styled terminal TUI & CLI controller for Antigravity Desktop.**

Connect directly to your live Antigravity Desktop workspace from any terminal or SSH session — with full **SGR 1006 mouse + keyboard dual control**, **Desktop folder project grouping**, **multi-line input & mid-run send-now queue**, **expandable TODO & thinking accordions**, **Turbo/Review permission control**, and **SSH-friendly OSC 52 clipboard copy**.

> **[Product Page & Interactive TUI Tour →](https://keithxc.github.io/agyd/)**

---

## Why agyd?

- **Standalone & Zero External Dependencies**: Built purely on Python 3.10+ stdlib (`curses`, `http.server`, `urllib`, `json`, `threading`). `agyd` bundles its own Antigravity Desktop plugin (`agyd-bridge` Sidecar + `PreToolUse` Hooks) and lightweight local daemon (`agyd serve` on `127.0.0.1:8790`) — zero third-party hubs, zero duplicate SQLite databases, and no 4,000-char prompt ceiling.
- **One Source of Truth (Reusable API)**: `agyd serve` exposes a clean, versioned `/api/v1/agy/...` HTTP+JSON & W3C SSE API directly over Antigravity Desktop so both `agyd` TUI/CLI and external mobile/web clients can share one bridge engine.
- **Neovim-First Craft**: Rounded box-drawing panes, Lualine-inspired status bar, and 6 built-in 256-color palettes (`TokyoNight Night`, `Catppuccin Mocha`, `Kanagawa Wave`, `Gruvbox Dark`, `Rosé Pine`, `Everforest Dark`) — auto-detecting `~/.local/state/nvim/colorscheme`.
- **Full Mouse + Keyboard Parity**: Wide-terminal **SGR 1006** extended mouse (> 95 columns), anchored top-bar dropdown popovers, clickable sidebar folder tree, clickable approval & send-now buttons, and full Vim-friendly keyboard navigation.
- **SSH-Friendly Copy & Selection**: Click `[Copy]` / `[Copy Code]` on any message or code fence to copy clean unwrapped text straight to your local clipboard over SSH via **OSC 52** (plus `pbcopy` / `wl-copy` / `xclip` locally), or press `F3` for Select Mode.

---

## Quick Start

### Install

```bash
git clone https://github.com/keithxc/agyd.git
cd agyd

# Option A: symlink the zero-dep launcher
ln -sf "$PWD/bin/agyd" ~/.local/bin/agyd

# Option B: editable install
pip install -e .
```

### Setup & Run (Standalone, SSH-First)

1. Install the standalone `agyd-bridge` plugin into Antigravity Desktop once on the desktop host:

```bash
agyd setup
# Restart Antigravity Desktop once so it loads the `agyd-bridge` sidecar & hooks
agyd doctor
```

2. Run `agyd` directly on the desktop host (auto-starts `agyd serve` on `http://127.0.0.1:8790` if not already running):

```bash
# Directly on the desktop host
agyd

# From any laptop, Linux workstation, or WSL over SSH
ssh -t <desktop-host> agyd
```

### Optional Remote / Shared Daemon Mode

Run `agyd serve` persistently on the desktop host so external clients or remote machines over a private tailnet / LAN can connect:

```bash
# On the desktop host
agyd serve --host 0.0.0.0 --port 8790 --token <your-api-token>

# On a remote client machine
agyd config --set-url http://<desktop-host>:8790 --set-token <your-api-token>
agyd doctor
agyd
```

Configuration and remembered UI preferences (last model, theme, sidebar/thought/TODO states, collapsed project folders, approval mode) persist to `~/.config/agyd/config.json` with `0600` permissions.

---

## CLI Commands

| Command | Description |
| :--- | :--- |
| `agyd` | Launch full-screen Neovim-styled split-pane Curses TUI (auto-starts local `agyd serve` daemon on `127.0.0.1:8790`) |
| `agyd setup [--uninstall]` | Install (or remove) the standalone `agyd-bridge` Antigravity Desktop plugin (Sidecar + `PreToolUse` Hooks) |
| `agyd serve [--host ...] [--port 8790] [--token ...] [--daemon\|--stop]` | Run or manage the standalone HTTP+SSE bridge daemon for TUI and external clients |
| `agyd ls [--archived]` | List Antigravity Desktop conversations with status, workspace, and approval indicators |
| `agyd add-project <folder> [-n name] [--mkdir]` | Register an existing or new folder as an Antigravity Desktop Project |
| `agyd chat [index_or_id] [-m model] [--tui]` | Open scrollback-friendly inline REPL (or attach TUI) for a conversation |
| `agyd new [-p project] [-m model] "<prompt>"` | Create a new Desktop conversation in a project and stream output |
| `agyd diff [index_or_id] [--scope working\|last_commit]` | Display colorized Git diff from the conversation's workspace |
| `agyd doctor` | Verify `agyd serve` daemon, `agyd-bridge` Sidecar, Hooks, and LS environment connectivity |
| `agyd config [--set-url ...] [--set-token ...] [--set-model ...] [--set-theme ...] [--set-lang en\|zh-TW\|zh-CN]` | Inspect or update host-local configuration |

---

## TUI Keyboard, Mouse & Slash Commands

| Feature | Keyboard / Slash | Mouse |
| :--- | :--- | :--- |
| **Top Bar Popovers** | `Ctrl-K` (Permission), `Ctrl-O` (Model), `/view`, `/copy`, `F1` (Menu) | Click `[Turbo▾]`, `[Model▾]`, `[View▾]`, `[Copy▾]`, `[Menu▾]` |
| **Folder Project Tree** | `Tab` / `Ctrl-B` sidebar, `j`/`k` move, `h`/`l` collapse, `Ctrl-P` add folder | Click folder to fold/expand, click conversation to switch, wheel scroll |
| **Multi-line Input** | `Ctrl-J`, `Shift+Enter`, `Alt+Enter`, trailing `\` + `Enter`, bracketed paste | Click composer to focus; `↑`/`↓` navigates lines or recalls sent history |
| **Mid-run Queue & Send Now** | `Enter` queues while running; `Ctrl-G` / `Ctrl+Enter` / `/sendnow` injects immediately | Click `[⚡ Send Now]` or `[✕ Clear]` on the live queue bar |
| **TODO & Thinking Process** | `Ctrl-T` / `/todo` expands TODO card; `Ctrl-R` / `/thought` toggles thinking & tools | Click top TODO strip or any `▸ 💭 Thinking` accordion header |
| **Approvals & Turbo Mode** | `Ctrl-K` / `/turbo` toggles pass-through vs intercept; `y`/`a`/`n` or `Ctrl-Y` / `F2` | Click `[✓ Allow]` / `[✓ Always]` / `[✕ Deny]` directly on card |
| **SSH Clipboard Copy** | `/copy` opens copy picker; `F3` / `/select` enters Select Mode (`Esc` exits) | Click `[Copy]` on any message, `[Copy Code]` on code blocks, or `Shift+Drag` |
| **Artifacts & Git Diff** | `Ctrl-A` / `/artifacts` (with `Proceed` button), `Ctrl-D` / `/diff` | Click Lualine Git branch pill or open via `[Menu▾]` |
| **Themes, Language & Quit** | `/theme` (6 Neovim presets), `/lang` (`en`/`zh-TW`/`zh-CN`), `Ctrl-Q` / `/q` | Click Lualine theme badge or open `[Menu▾]` |

---

## Architecture & Standalone Daemon API

`agyd` is a self-contained Antigravity Desktop bridge engine (`agyd-bridge` plugin + `agyd serve` daemon) plus TUI/CLI client. External apps can connect to `agyd serve` over HTTP+JSON & W3C SSE (`/api/v1/agy/...`):

- `GET /health` & `GET /api/v1/agy/status` — Daemon, Sidecar, and Hooks health
- `GET /api/v1/agy/models` — Live available models from `agy models`
- `GET /api/v1/agy/conversations` — Conversation list, project folders, and run state
- `POST /api/v1/agy/conversations/new` — Start a new conversation in a workspace project
- `GET /api/v1/agy/conversations/{id}` — Full paginated `transcript.jsonl` history, TODO steps, artifacts, live `ask_question`, and pending approvals
- `GET /api/v1/agy/conversations/{id}/events` — Real-time W3C SSE stream (`state`, `delta`) with optional `approval_intercept=0|1`
- `POST /api/v1/agy/conversations/{id}/send` — Send, queue, or inject prompts (up to 2 MiB)
- `POST /api/v1/agy/conversations/{id}/answer-question` — Resolve live `PreToolUse`-intercepted `ask_question` prompts or hand back to Desktop
- `POST /api/v1/agy/approvals/{apr_id}/resolve` — Allow, always-allow tool, or deny a pending `PreToolUse` approval
- `GET /api/v1/agy/conversations/{id}/diff` & `/artifact` — Workspace Git diffs and Markdown artifacts
- `POST /api/v1/agy/projects` — Register a local directory as an Antigravity project

Environment variables: `AGYD_URL` / `AGYD_HUB_URL`, `AGYD_API_TOKEN`, `AGYD_DAEMON_HOST`, `AGYD_DAEMON_PORT`, `AGYD_BRIDGE_PORT`, `AGYD_STATE_DIR`, `AGYD_LOG_FILE`, `AGYD_NODE_ID`, `AGYD_THEME`, `AGYD_LANG` (`en` default, `zh-TW`, `zh-CN`), `AGYD_APPROVAL_INTERCEPT`, `AGYD_CONFIG`.

---

## Development & Testing

```bash
python3 -m py_compile agyd/*.py tests/test_agyd.py
pytest -v tests/test_agyd.py
```

---

## License

Released under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) (`LicenseRef-MITNC-1.0`). Built by [KeithMo](https://keithxc.github.io/).
