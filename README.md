# Ghost Deck

A physical dashboard for Cursor sessions dispatched through Ghost/Hermes, projected onto the six translucent Agent Keys of the Work Louder/OpenAI Codex Micro.

Ghost Deck is a standalone companion. It does not modify `ghost_cursor` or Hermes core.

## Install

This is a source release installed directly from GitHub — Ghost Deck is not published on PyPI. Installs use [uv](https://docs.astral.sh/uv/).

On the Mac (renderer, watchdog, doctor), install the release tag as an isolated tool. `uv tool install` builds the package into its own private environment and puts a single `ghost-deck` executable on your PATH, and pinning the tag makes the install reproducible:

```bash
uv tool install "ghost-deck[mac] @ git+https://github.com/ashah360/ghost-deck.git@v0.5.0"
```

Equivalent from a local checkout:

```bash
git clone https://github.com/ashah360/ghost-deck.git && cd ghost-deck
git checkout v0.5.0
uv tool install '.[mac]'
```

On the serving host, and for development, work from a checkout instead — `uv sync --extra dev`, then `uv run ghost-deck ...`, as shown in the sections below.

## Status

Design approved. Feasibility verified on a Codex Micro running firmware v0.6.1 over USB:

- Cursor `bcId` deep links select the exact session in the native Cursor Agents Window.
- FreeMicro can read Agent Keys and the top-left dial while Work Louder Input keeps Layer 2 mappings active.
- Per-Agent-Key status lighting, Wispr hold, Send, command keys, and USB reconnect coexist.

Implemented so far:

- **Phase 1 — server core.** Registry projection, sticky slots, private SQLite state, atomic snapshots, ack/retention, `ghost-deck snapshot` smoke CLI.
- **Phase 2 — server service.** `ghost-deck serve`: a long-lived sidecar that owns the store, polls the registry at a restrained cadence, and serves the authenticated snapshot API (`/v1/snapshot`, `/v1/stream` SSE, `/v1/sessions/{uid}/ack`, `/v1/health`) on `127.0.0.1` only. Systemd user-unit template plus `install-server --dry-run` rendering.
- **Phase 3 — Mac client core.** `ghost-deck mac`: an authenticated SSE feed, a pure bank/board renderer, a narrow FreeMicro 0.5.0 hardware adapter (fail-closed to per-Agent-Key `v.oai.thstatus` writes only), Cursor deep-link navigation, and bounded idempotent acks. Verified end to end against an in-process server with fake hardware; **physical end-to-end on the pad has not been run yet and remains required** before this phase is called done.
- **Phase 4 — Mac operations.** A supervised OpenSSH local forward inside the client (`--ssh-destination`), a durable health file, an independent `ghost-deck mac-menubar` watchdog that turns visibly unhealthy when the controller dies, render-only launchd LaunchAgents (`install-mac --dry-run`), and a read-only `mac doctor`. Verified through a non-hardware operations harness (fake ssh child, real TCP relay, real SSE feed, real health file, pure menu model); **the physical install on the Mac has not been run yet**.
- **Phase 5 — simulator & video.** A deterministic browser-based Codex Micro simulator (`demo/`) plus a reproducible offline MP4/GIF export. The scenario is **synthetic sessions rendered through the real Ghost Deck board renderer** — the same `Snapshot`/`SlotView` models, sticky allocator, bank helpers, and `render_board` the Mac client uses — **not footage of physical hardware**. See [Demo & video export](#demo--video-export).

Not implemented yet — coming next: Cursor-API outage reconciliation (cross-checking registry state against the Cursor API when the gateway is down).

## Architecture boundary

Two programs, one SQLite database, one narrow versioned snapshot schema:

- The **server sidecar** (this repo, `ghost-deck serve`) observes the ghost_cursor persisted handle registry **read-only**, never writes under `~/.hermes`, and is the only durable writer for slots, acknowledgements, and normalized status. It is deliberately decoupled from the gateway's process lifecycle: through gateway restarts and missing/malformed registry periods it keeps serving its last-good snapshot.
- The **Mac renderer** (this repo, `ghost-deck mac`) consumes complete versioned snapshots; duplicates and reordering are harmless. It renders exactly six typed LED frames per bank and never mutates anything except idempotent acknowledgements.

Transport for v1 is loopback only: the server binds `127.0.0.1`, and the Mac reaches it through a supervised SSH local forward. No TLS, no public bind.

The HTTP layer uses [aiohttp](https://docs.aiohttp.org/) — one small, mature dependency for a long-lived HTTP/1.1 server with backpressure-aware streaming writes, instead of hand-rolled (and brittle) SSE on raw asyncio streams. No framework stack on top of it.

## Running the server

```bash
uv run ghost-deck serve                 # defaults shown below
uv run ghost-deck serve --port 8642 \
  --registry ~/.hermes/state/ghost_cursor_handles.json \
  --state ~/.local/share/ghost-deck/deck.sqlite3 \
  --token-file ~/.config/ghost-deck/token
```

On first startup the server generates a bearer token from 32 random bytes and stores it at the token file (`0600`, inside a `0700` app-owned directory). The token is never logged. All `/v1/*` endpoints — including SSE and health — require `Authorization: Bearer <token>`.

Query the API with the token read from the file, without putting it in argv or logs:

```bash
token_header() { printf 'Authorization: Bearer %s\n' "$(< ~/.config/ghost-deck/token)"; }

curl -sS -H @<(token_header) http://127.0.0.1:8642/v1/health
curl -sS -H @<(token_header) http://127.0.0.1:8642/v1/snapshot
curl -sSN -H @<(token_header) http://127.0.0.1:8642/v1/stream   # SSE: full snapshot per event
curl -sS -X POST -H @<(token_header) http://127.0.0.1:8642/v1/sessions/<uid>/ack
```

`/v1/stream` sends a complete `snapshot` event immediately on connect and whenever the revision changes, with `: heartbeat` comments while quiet. Events are never deltas; a reconnecting client always receives current state.

The one-shot smoke command still works and shares the same database schema:

```bash
uv run ghost-deck snapshot --state "$(mktemp -d)/deck.sqlite3"
```

## Running the Mac client (development, manual)

The Mac client is macOS-only (`ghost-deck mac` refuses any other platform before touching the network or the pad) and needs the `mac` extra, which pins the physically verified FreeMicro 0.5.0 transport:

```bash
uv tool install "ghost-deck[mac] @ git+https://github.com/ashah360/ghost-deck.git@v0.5.0"
# or on a checkout: uv sync --extra mac
```

For a manual development run, forward the server's loopback port yourself, copy the server's token file to the Mac, and start the client (the production install below supervises the forward for you):

```bash
ssh -N -L 8642:127.0.0.1:8642 <serving-host> &   # manual stand-in for the supervised forward
ghost-deck mac --server-url http://127.0.0.1:8642 \
  --token-file "$HOME/Library/Application Support/Ghost Deck/server-token"
```

`--token-file` defaults to `~/Library/Application Support/Ghost Deck/server-token` — the same Mac-native location the production runbook, `install-mac`, and `mac doctor` use — so the flag is only needed for a non-default location.

Requirements on the Mac: the terminal needs **Input Monitoring** for the non-seizing IOKit open, and Work Louder Input can (and should) stay open — this client owns only the six Agent Keys and the top-left dial.

`--server-url` is restricted to plain HTTP on loopback (`http://127.0.0.1:<port>`, `http://localhost:<port>`, or `http://[::1]:<port>`, no path/userinfo/query/fragment): the client sends a bearer token on every request and must only ever talk to the local end of the SSH forward, never to a remote host in cleartext.

What the six Agent Keys mean (colours are the verified Codex Micro factory values):

| Key state | Look |
|---|---|
| empty slot | very dim breathing white |
| assigned, idle | solid white |
| running | solid blue `#304FFE` |
| completed, unread | solid green `#00FF4C` |
| failed/timeout, unread | solid red `#FF0033` |
| cancelled, unread | solid amber `#FF6D00` |
| acknowledged terminal (grace) | same hue, dimmed |
| feed down (stale/auth/protocol) | all six breathing amber, synchronized |

Pressing an occupied key opens that slot's exact session in the native Cursor Agents window via the verified `cursor://anysphere.cursor-deeplink/background-agent?bcId=...` deep link (never a browser), and acknowledges the session if it was terminal and unread. The dial pages through banks of six global slots (turn = step with wraparound, press = back to `Agents 1-6`); slot positions within a bank never shift. On exit the client restores all six Agent Keys to solid white and says so honestly if the pad was unreachable.

The client core is covered by a non-hardware end-to-end harness (real server → SSE → renderer → fake pad), but the **physical** end-to-end on a real Codex Micro is still required and has not been claimed.

## macOS operations (production install)

The production shape adds three pieces to the client, all verified end to end without hardware — the physical install on the Mac has not been claimed yet:

- **Supervised SSH forward.** With `--ssh-destination USER@HOST`, `ghost-deck mac` spawns macOS's built-in `/usr/bin/ssh` from an argument list (never a shell) with `-NT`, `BatchMode=yes`, `ExitOnForwardFailure=yes`, keepalives (15 s × 3), and a loopback-bound local forward `127.0.0.1:<local>:127.0.0.1:<remote>`; it respawns the child with bounded exponential backoff and terminates/reaps it on shutdown, so no orphan tunnel survives the client. Readiness is a successful TCP connect to the local forwarded port — never "the ssh process exists" — and the feed simply stays amber until then. The destination is validated to a narrow `user@hostname` shape (no URIs, ports, whitespace, or option-like syntax). Without `--ssh-destination`, the manual-forward development flow above is preserved exactly. The Mac never holds a Cursor API key; the only secret on it is the narrow Ghost Deck bearer token.
- **Durable health file.** The client atomically writes `~/Library/Application Support/Ghost Deck/health.json` (file `0600` in a `0700` directory; `--health-file` to relocate) at least once per second and immediately on transitions: client/feed/pad/tunnel state, current bank, last snapshot revision, and the last non-secret error. No token, prompt, path, handle, SSH destination, or session id ever appears in it.
- **Independent menu-bar watchdog.** LEDs freeze when the controller dies, so liveness is judged by a *separate* process: `ghost-deck mac-menubar` (a [rumps](https://github.com/jaredks/rumps) status item, BSD-3-Clause, installed with the `mac` extra) polls the health file once per second. The title never relies on colour alone: `GD ✓` healthy, `GD !` degraded (feed, pad, or tunnel down), `GD ×` dead (missing/malformed health file, a stopped/failed controller, or a heartbeat outside the 8-second freshness window in either direction — never optimistic). The menu shows read-only detail rows; the only action is *Quit Menu Bar*, and a clean quit stays quit until the next login or bootstrap.

### Install runbook

1. Install with the Mac extra, pinned to the release tag (see [Install](#install) — an isolated executable, no venv to manage):

```bash
uv tool install "ghost-deck[mac] @ git+https://github.com/ashah360/ghost-deck.git@v0.5.0"
```

2. Trust the host key and prove key auth, once, interactively. The LaunchAgent runs ssh in `BatchMode` and must never prompt — if this command asks for a password, set up key authentication first:

```bash
ssh USER@HOST true
```

3. Copy **only the server's token file** to the Mac and make it private (placeholder paths — never put a token value in a command line). The support directory is created `0700` up front — the client never loosens a pre-existing directory's permissions, so it must be born private:

```bash
install -d -m 700 "$HOME/Library/Application Support/Ghost Deck"
scp 'USER@HOST:~/.config/ghost-deck/token' "$HOME/Library/Application Support/Ghost Deck/server-token"
chmod 600 "$HOME/Library/Application Support/Ghost Deck/server-token"
```

4. Run the client once in the foreground for physical validation (grant Input Monitoring when prompted; the Agent Keys should render the live board). The token is read from the path above by default:

```bash
ghost-deck mac --ssh-destination USER@HOST
```

5. Render the two LaunchAgents (render-only — `install-mac` never writes) and bootstrap them. Both restart only after a crash or nonzero exit — the watchdog outlives the client by being an independent process, and its *Quit Menu Bar* action honestly stays quit until the next login or bootstrap. There is deliberately no launchd ordering between them — the feed's reconnect loop handles the tunnel and server coming up in any order:

```bash
mkdir -p ~/Library/LaunchAgents "$HOME/Library/Logs/Ghost Deck"
ghost-deck install-mac --dry-run --component client --ssh-destination USER@HOST \
  > ~/Library/LaunchAgents/com.ghost-deck.mac.plist
ghost-deck install-mac --dry-run --component menubar \
  > ~/Library/LaunchAgents/com.ghost-deck.menubar.plist
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.ghost-deck.mac.plist
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.ghost-deck.menubar.plist
```

The plists carry the token file *path* only — never a token value or any Cursor credential — and log to `~/Library/Logs/Ghost Deck/`.

### Check the install

`ghost-deck mac doctor` is a narrow read-only check: platform, executable on PATH, token file presence and permissions, the ssh binary, the controller's health document (judged by the watchdog's own rules — OK only for a running controller with a fresh heartbeat, so a dead controller fails the doctor; a degraded feed/pad/tunnel is reported in the detail but keeps the check OK), a TCP connect to the local forwarded port, and the FreeMicro import. It reports and exits — it never creates, repairs, or clicks anything:

```bash
ghost-deck mac doctor
```

### Uninstall / disable

```bash
launchctl bootout gui/$UID/com.ghost-deck.mac       # stop + disable the client
launchctl bootout gui/$UID/com.ghost-deck.menubar   # stop + disable the watchdog
rm ~/Library/LaunchAgents/com.ghost-deck.mac.plist \
   ~/Library/LaunchAgents/com.ghost-deck.menubar.plist
```

`launchctl bootout` both stops the process and unloads the agent until it is bootstrapped again; re-enable by re-running the `bootstrap` commands above. To remove all Ghost Deck state from the Mac afterwards, delete `~/Library/Application Support/Ghost Deck/` and `~/Library/Logs/Ghost Deck/`.

## Demo & video export

`demo/index.html` is a self-contained local page (no framework, no CDN, no network): an original HTML/CSS drawing of a generic Codex Micro on a dark studio surface, with the six translucent Agent Keys, the top-left dial, and a compact side rail (connection, one-based bank name, revision, a persistent key legend built from the renderer's real resolved frames, and a terse event log). **Everything on it is simulated session data drawn by the real Ghost Deck board renderer — it is not footage of physical hardware, and it never talks to a server or opens Cursor.**

The scripted timeline lives in `demo/scenario.json` (schema `ghost-deck-demo/1`), generated by `ghost_deck.demo.scenario` from the real `Snapshot`/`SlotView` models, the sticky slot allocator, the bank helpers, and `render_board`. The page's JavaScript only displays already-resolved LED frames; it re-derives no status, colour, or bank policy. All identifiers are obviously synthetic (`demo-uid-NN`, all-zero `bc-` UUIDs, `example.invalid` repositories), which a committed privacy-scan test enforces.

Open the page directly in a browser to explore it interactively (play/pause/reset, a scrubber, dial CW/CC/press, clickable keys that log the simulated deep-link and ack intent; `prefers-reduced-motion` is respected). Programmatic access: `window.ghostDeckDemo.ready`, `.durationMs`, and `.seek(ms)` — a deterministic repaint independent of the wall clock.

One command reproduces the scenario, every frame, both videos, their verification, and a review contact sheet (requires `uv sync --extra dev`, `ffmpeg`, and a locally installed Chromium/Chrome — set `GHOST_DECK_DEMO_BROWSER` to pick one explicitly):

```bash
uv run python -m ghost_deck.demo.export
```

It renders the page headlessly at fixed 30 fps timestamps into `artifacts/frames/`, encodes `artifacts/ghost-deck-demo.mp4` (H.264 yuv420p 1920x1080, 30 fps, ~30 s, no audio) and an optimized `artifacts/ghost-deck-demo.gif` preview, verifies both with ffprobe (codec, dimensions, frame rate, duration, frame counts), and writes `artifacts/contact-sheet.png` — a 2x2 1920x1080 grid of the opening link-down, mixed-outcome, Bank 2, and final reconnected frames — for visual review. `artifacts/` is git-ignored — the videos are local deliverables, not repository content. Rendering is deterministic: a browser test asserts that selected frames hash identically across two separate browser launches.

## Systemd (user unit)

The repo ships a unit template (`src/ghost_deck/data/ghost-deck.service`) with `Restart=on-failure` and no dependency on any Hermes/gateway unit. Nothing installs automatically; render and install it yourself:

```bash
ghost-deck install-server --dry-run                       # prints the rendered unit on stdout
mkdir -p ~/.config/systemd/user
ghost-deck install-server --dry-run > ~/.config/systemd/user/ghost-deck.service
systemctl --user daemon-reload
systemctl --user enable --now ghost-deck.service
```

## Development

```bash
uv sync --extra dev
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

## Design

[`AGENTS.md`](AGENTS.md) is the governing architecture and engineering contract for this repository: the product invariants, the complexity budget, and the toolchain quality gates. Implementation must not drift from it.
