# keylogarithm

> A self-contained, lock-free macOS keystroke-capture daemon with a
> built-in SPA dashboard and a Python-side corpus extractor. The data
> substrate for [pLerOOMa](./blueprint.md#the-pleromacontext).

```
 ─────────────────────────────────────────────────────────────────────────
  every keystroke  →  ring buffer  →  SQLite (WAL)  →  /corpus prose view
 ─────────────────────────────────────────────────────────────────────────
```

🦊 **One-line elevator pitch.** A personal-scale macOS daemon that
captures every keystroke (with rich per-event metadata) into a local
SQLite database, plus a single-page dashboard that lets you watch it
happen live, browse the corpus as readable prose, and analyse your own
typing patterns.

---

## what it captures

| Field | Source | Use |
|---|---|---|
| `ts_unix_us` | `gettimeofday` | human-readable timeline |
| `mach_ts_ns` | `CGEventGetTimestamp` | monotonic, sub-ms inter-keystroke timing |
| `event_type` | `kCGEventKeyDown` / `KeyUp` / `FlagsChanged` | granularity |
| `keycode` | `kCGKeyboardEventKeycode` | physical key |
| `characters` | `CGEventKeyboardGetUnicodeString` | what was typed (UTF-8) |
| `modifier_flags` | `CGEventGetFlags` | shift/ctrl/opt/cmd state |
| `is_repeat` | `kCGKeyboardEventAutorepeat` | held-key vs intentional |
| `app_bundle_id` | `NSWorkspace.frontmostApplication` | which app |
| `source_pid` | `kCGEventSourceUnixProcessID` | filter out password-manager auto-fills |

Foreground-app changes are captured into a separate `context_events`
table so the schema scales cleanly when window-title tracking comes
online in v0.2.

## what it does NOT capture

- **Password fields.** macOS suppresses event taps from seeing
  keystrokes while a `kSecureEventInputEnabled` field has focus. This
  is by design and is the right behavior.
- **Mouse events.** Out of scope for the language layer.
- **Pasted content.** Pastes are a separate hook (clipboard polling) —
  deferred to v0.2.
- **Other devices.** macOS only, single device.

---

## five-command set-up

You need: macOS, Xcode Command Line Tools (for `cmake` + clang), Python
3.10+.

```bash
git clone <repo-url> "keylogarithm (1)" && cd "keylogarithm (1)"
make build               # cmake configure + compile → ./build/plerooma-logger
make install             # writes LaunchAgent plists to ~/Library/LaunchAgents/
make permissions         # opens Finder + Accessibility pane — drag the
                         # binary onto the list and toggle on
make permissions-input   # ...and Input Monitoring
make start               # bootstraps both LaunchAgents into launchd
```

Then `make open` to launch the dashboard at <http://127.0.0.1:9876>, and
click the orange **Start** button to begin capturing.

**The daemon always launches paused.** This is intentional and is the
right call for a tool that captures every keystroke. You must explicitly
enable capture via the dashboard or socket `start` op every time the
daemon restarts.

> **macOS TCC gotcha.** When you rebuild C++ code, the binary's content
> hash (cdhash) changes, and TCC silently revokes the Accessibility +
> Input Monitoring grants. The fix is fast: open System Settings →
> Privacy & Security → Accessibility, **toggle the existing
> `plerooma-logger` entry off then back on** (forces TCC to re-read the
> binary), do the same for Input Monitoring, then `make restart-daemon`.
> See [CLAUDE.md](../CLAUDE.md#macos-tcc-gotcha-this-will-bite-you) for
> the full story.

---

## daily-use cheat sheet

```bash
make open                # http://127.0.0.1:9876 in your browser
make restart-daemon      # restart after TCC change / config edit
make restart-dashboard   # restart after editing dashboard.py
make logs                # tail both daemon + dashboard error logs
make db                  # interactive sqlite3 shell on the events DB
make count               # SELECT COUNT(*) FROM events;
make extract             # write today's corpus to data/corpus/YYYY-MM-DD.txt
make extract-all         # one .txt per day with data
make backup              # safe SQLite .backup → data/backups/
make dev                 # foreground daemon + dashboard (for hacking)
```

Run `make` (no args) for the full target list with paths.

---

## the dashboard, in one screenshot's worth of words

Four routes, all served from the same single-page app:

- **`/`** — at-a-glance: status dot, persistent Start/Pause button, three
  metric tiles (events, uptime, DB size), Health panel, top-5 apps
  preview.
- **`/live`** — the typing observatory. Big amber WPM gauge (10s window),
  events/sec, "What you just typed" panel that replays your last ~500
  events as flowing prose (backspaces honoured, Cmd-shortcuts skipped),
  filterable events table.
- **`/corpus`** — the readable archive. Date picker + threshold
  dropdowns + raw-mode toggle. In block mode: prose chunks demarcated
  by `[App]` headers with pause indicators. In raw mode: a single
  stream with inline `[App]` markers and `------` dividers at >=30s
  gaps. Newest sections at top.
- **`/analytics`** — totals, top-20 apps, hour-of-day histogram,
  most-pressed-keys grid, plus a placeholder for qwopus-insights (the
  agentic analytical layer coming in v0.2).

---

## where things live (post-refactor)

The project is **self-contained**: everything except the LaunchAgent
plists lives inside the repo.

```
keylogarithm (1)/
├── keylogger.hpp                 # header-only C++ library (the heart)
├── main.mm                       # Objective-C++ entry point
├── dashboard.py                  # Python sidecar: HTTP + SPA + extractor
├── CMakeLists.txt
├── Makefile                      # the user-facing wrapper
├── com.plerooma.logger.plist.in     # LaunchAgent template — daemon
├── com.plerooma.dashboard.plist.in  # LaunchAgent template — dashboard
├── build/
│   └── plerooma-logger           # the binary, runs in place
├── data/                         # gitignored — your corpus
│   ├── keylogger.db              # SQLite (WAL)
│   ├── config.json               # auto-generated on first run
│   ├── logger.sock               # Unix socket the daemon listens on
│   ├── logger.pid
│   └── corpus/                   # one .txt per day after make extract-all
├── logs/                         # gitignored
├── docs/                         # 👈 you are here
│   ├── README.md
│   ├── blueprint.md
│   └── implementation.md
├── design_doc.md                 # canonical design (v0.1)
├── walkthrough.md                # pedagogical tour
└── CLAUDE.md                     # notes for AI agents picking up the repo
```

Only one thing lives outside the repo: `~/Library/LaunchAgents/com.plerooma.{logger,dashboard}.plist`. macOS forces this; everything else is local.

---

## where to go next

| If you want... | Read... |
|---|---|
| The vision + philosophy + shape | [`blueprint.md`](./blueprint.md) |
| The reference for every component | [`implementation.md`](./implementation.md) |
| A guided tour of the code | [`../walkthrough.md`](../walkthrough.md) |
| The locked-in design decisions | [`../design_doc.md`](../design_doc.md) |
| Notes for AI agents working on this | [`../CLAUDE.md`](../CLAUDE.md) |

---

## a note on intent

This is a **personal-scale tool**. It runs on one machine, captures one
user's typing, and stores it on local disk only. It is built so the
user's AI agents (in [pLerOOMa](./blueprint.md#the-pleromacontext)) can
read the user's typing at higher resolution than curated writing can
offer. The motivation is **intimacy with one's own future AI selves**,
not surveillance.

The choice of C++ for the core is partly aesthetic — see
[`blueprint.md`](./blueprint.md#why-c) for why that's not a problem.

---

— Drafted by Claude Opus 4.7 · _kyuubaude_ 🦊
