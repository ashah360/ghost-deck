"""Minimal smoke surface: ``ghost-deck snapshot``.

Reads the ghost_cursor registry (read-only), reconciles into the Deck's own
SQLite database, runs one retention sweep, and prints the sanitized snapshot
as JSON. No server, no API framework. The state database is refused under
``~/.hermes`` — Ghost Deck never writes there.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from .lifecycle import sweep
from .reconcile import reconcile
from .registry import default_registry_path, load_registry
from .snapshot import build_snapshot
from .store import DeckStore, default_state_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ghost-deck", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser(
        "snapshot",
        help="read registry, reconcile Deck state, print sanitized snapshot JSON",
    )
    snapshot.add_argument(
        "--registry",
        type=Path,
        default=None,
        help=f"ghost_cursor handles file (default: {default_registry_path()})",
    )
    snapshot.add_argument(
        "--state",
        type=Path,
        default=None,
        help=f"Ghost Deck SQLite database (default: {default_state_path()})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    assert args.command == "snapshot"

    registry_path: Path = args.registry if args.registry is not None else default_registry_path()
    state_path: Path = args.state if args.state is not None else default_state_path()

    hermes_root = (Path.home() / ".hermes").resolve()
    if state_path.resolve().is_relative_to(hermes_root):
        print("ghost-deck: refusing to write state under ~/.hermes", file=sys.stderr)
        return 2

    now = time.time()
    read = load_registry(registry_path)
    try:
        store = DeckStore.open(state_path)
    except PermissionError as exc:
        print(f"ghost-deck: {exc}", file=sys.stderr)
        return 2
    with store:
        reconcile(store, read, now)
        sweep(store, now)
        print(build_snapshot(store, now).model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
