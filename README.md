# Ghost Deck

A physical dashboard for Cursor sessions dispatched through Ghost/Hermes, projected onto the six translucent Agent Keys of the Work Louder/OpenAI Codex Micro.

Ghost Deck is a standalone companion. It does not modify `ghost_cursor` or Hermes core.

## Status

Design approved. Feasibility verified on a Codex Micro running firmware v0.6.1 over USB:

- Cursor `bcId` deep links select the exact session in the native Cursor Agents Window.
- FreeMicro can read Agent Keys and the top-left dial while Work Louder Input keeps Layer 2 mappings active.
- Per-Agent-Key status lighting, Wispr hold, Send, command keys, and USB reconnect coexist.

Implemented so far:

- **Phase 1 — server core.** Registry projection, sticky slots, private SQLite state, atomic snapshots, ack/retention, `ghost-deck snapshot` smoke CLI.
- **Phase 2 — server service.** `ghost-deck serve`: a long-lived sidecar that owns the store, polls the registry at a restrained cadence, and serves the authenticated snapshot API (`/v1/snapshot`, `/v1/stream` SSE, `/v1/sessions/{uid}/ack`, `/v1/health`) on `127.0.0.1` only. Systemd user-unit template plus `install-server --dry-run` rendering.

Not implemented yet — coming next: Cursor-API outage reconciliation (cross-checking registry state against the Cursor API when the gateway is down), Mac renderer, HID, and navigation.

## Architecture boundary

Two programs, one SQLite database, one narrow versioned snapshot schema:

- The **server sidecar** (this repo, `ghost-deck serve`) observes the ghost_cursor persisted handle registry **read-only**, never writes under `~/.hermes`, and is the only durable writer for slots, acknowledgements, and normalized status. It is deliberately decoupled from the gateway's process lifecycle: through gateway restarts and missing/malformed registry periods it keeps serving its last-good snapshot.
- The **Mac renderer** (future) consumes complete versioned snapshots; duplicates and reordering are harmless.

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

The canonical design specification is maintained in Notion under Design Docs & Plans. The governing invariants are duplicated in `AGENTS.md` so implementation cannot drift from them.
