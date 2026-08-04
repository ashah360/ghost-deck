# Contributing

Ghost Deck is a small codebase with a deliberate complexity budget. [`AGENTS.md`](AGENTS.md) is the governing engineering contract — read it first; changes that violate its invariants will not land.

## Setup

```bash
git clone https://github.com/ashah360/ghost-deck.git
cd ghost-deck
uv sync --extra dev
```

## Quality gates

All four must pass; CI runs them on Python 3.11 and 3.13:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

The demo browser tests need a locally installed Chromium/Chrome (set `GHOST_DECK_DEMO_BROWSER` to pick one explicitly). They skip locally when no browser exists; CI asserts a browser is present so they always run there.

## Non-negotiable rules

- **Privacy.** Never commit real session data: no tokens, registry records, session identifiers, prompts, or local paths. Fixtures and demo data use obviously synthetic identifiers (`demo-uid-NN`, all-zero `bc-` UUIDs, `example.invalid` repositories); a committed privacy-scan test enforces this for the demo scenario.
- **Hardware safety.** No destructive hardware actions. The Mac client writes only per-Agent-Key status lighting; firmware, layouts, and the Mic/Send/command mappings belong to Work Louder Input.
- **Read-only Ghost boundary.** The ghost_cursor registry is observed read-only; never write under `~/.hermes/`.

## Pull requests

One narrow change per PR, with tests that assert the governing invariants rather than broad snapshots. No new dependencies, frameworks, or speculative abstractions without prior discussion in an issue.
