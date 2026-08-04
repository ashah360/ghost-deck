# Engineering contract

## Product invariants

- Ghost Deck is a standalone companion. Never modify or import private `ghost_cursor` modules.
- Observe Ghost's persisted handle registry read-only; never write under `~/.hermes/`.
- Assign a slot only after the first actual Cursor run is dispatched.
- Slot assignments are sticky. Existing assignments never shift or compact.
- The server sidecar is the only durable writer for slots, acknowledgements, and normalized status.
- Running sessions never auto-release. Acknowledged terminal sessions release after 15 minutes; unacknowledged terminal sessions after 7 days.
- Deterministic statuses only: idle, running, completed, failed, timeout, cancelled.
- No destructive hardware actions in v1.
- The Mac renders complete versioned snapshots; duplicates and reordering are harmless.
- Empty Agent Keys remain very dim breathing white; assigned idle is brighter solid white.
- Cursor navigation uses the verified `cursor://anysphere.cursor-deeplink/background-agent?bcId=...` path behind an adapter. Never silently fall back to a browser.
- Work Louder Input continues to own Mic, Send, and command mappings.

## Complexity budget

Two programs, one SQLite database, one narrow versioned snapshot schema. No generic event bus, plugin framework, multi-tenant platform, or speculative policy engine.

## Toolchain

- Python 3.11+
- `uv sync --extra dev`
- `uv run ruff check .`
- `uv run ruff format --check .`
- `uv run mypy`
- `uv run pytest`

Use strict typed boundaries. Keep allocation and normalization logic pure. Tests should assert governing invariants rather than broad snapshots.
