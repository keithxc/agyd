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

- `agyd` — Launch full-screen Neovim-styled split-pane Curses TUI (Desktop Folder Tree + Chat + Live Tools/Steps + Approval Card + Running Queue + Modals)
- `agyd ls [--archived]` — List `mm4` Desktop AGY conversations
- `agyd add-project <folder> [-n name] [--mkdir]` — Register a folder (or create a new one) as an Antigravity Desktop Project
- `agyd chat [index_or_id]` — Scrollback-friendly inline REPL (defaults to latest conversation)
- `agyd new [-p project] [-m model] "<prompt>"` — Create a new Desktop AGY conversation on `mm4`
- `agyd diff [index_or_id]` — Colorized Git diff from the conversation's `mm4` workspace
- `agyd doctor` — Verify `mm4` Hub, Desktop Sidecar, and Hooks health
- `agyd config --set-url ... --set-token ... --set-theme ...` — Manage host-local connection & theme config

## TUI Shortcuts, Mouse & Slash Commands

- **Full Dual Keyboard + Mouse**: every panel, top bar pill, Lualine badge, sidebar row, approval card, queue strip, and modal dialog (including `[✓ 确认]` / `[✕ 取消]` / `[✕]` corner close) works with both mouse click/wheel and keyboard shortcuts
- **Copy & Text Selection (SSH-friendly)**:
  - Click `[复制]` on any message header or `[复制代码]` on any code block (or top bar `[复制▾]` / `/copy`) to copy clean, unwrapped text straight to your local clipboard over SSH via **OSC 52** (+ local `pbcopy`)
  - Press **`F3`** (or `/select`) to enter **Select Mode** (releases mouse capture & hides sidebar so normal mouse drag selects clean chat text; press `F3` or `Esc` to resume)
  - In normal mode, holding **`Shift` + mouse drag** also selects natively in Windows Terminal / iTerm2 / macOS Terminal
- **Turbo Default & Permission Mode (`Ctrl-K` / `/turbo` / click `[⚡Turbo]`)**: defaults to pass-through (honoring your Desktop `Turbo` / `Auto` / `Review` preset with zero extra terminal popups); toggle `[🛡需审批]` anytime to intercept sensitive tools in `agyd`
- **Multi-line input**: `Ctrl-J`, `Shift+Enter`, `Alt+Enter`, trailing `\` + `Enter`, or multi-line bracketed paste insert newlines cleanly; `↑`/`↓` navigate lines or recall sent history
- **Mid-run Queue & Send Now**: while AGY is running, `Enter` queues the follow-up message; click `[⚡ 立即发送]` or press `Ctrl-G` / `Ctrl+Enter` / `/sendnow` to inject immediately into the running turn
- **Approvals**: click `[✓ 允许]` / `[✓ 同类放行]` / `[✕ 拒绝]` directly on the card, press `Ctrl-Y` / `F2` for detail modal, or enter `y`/`a`/`n` while approval is pending
- `F1` / `/` (or click Lualine mode pill / `[⌘]`): open interactive Command Palette
- `Ctrl-T` / `/todo` (or click the top TODO bar): expand/collapse the multi-item TODO checklist card
- `Ctrl-R` / `/thought` (or click any `▸ 💭 思考过程` line in chat): expand/collapse thinking process & tool-call details
- `Ctrl-P` / `/add-project`: browse or create a folder and add it as an Antigravity Project
- `Ctrl-N` / `/new`: create a new Desktop AGY conversation in any project
- `Ctrl-A` / `/artifacts`: browse & preview Markdown plans/artifacts + one-key/click `Proceed` approval
- `Ctrl-D` / `/diff` (or click Lualine Git branch pill): open colorized Git diff viewer
- `Ctrl-O` / `/model` (or click `[Model]` pill): pick reasoning model
- `/theme` (or click `[主题]` / Lualine theme pill): switch Neovim colorscheme (`tokyonight-night`, `catppuccin`, `kanagawa`, `gruvbox`, `rose-pine`, `everforest`; auto-reads `~/.local/state/nvim/colorscheme`)
- `Tab` / `Ctrl-B`: switch focus or toggle left sidebar (`j`/`k`/`h`/`l`/`n`/`a`/`p`/`x`/`A`/`/` in sidebar)
- `PgUp` / `PgDn` / `Alt+↑` / `Alt+↓` / mouse wheel / `/more`: scroll & load older history messages
- `Ctrl-Q` / `Ctrl-C` / `/q`: quit
