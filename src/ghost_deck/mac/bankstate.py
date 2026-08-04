"""Client-local persisted bank index.

The chosen bank is the only state the Mac client owns: one small private
JSON file (``{"bank": N}``) so the pad comes back on the same bank after a
restart. It is a convenience cache, never a source of truth — anything
missing, malformed, or out of range simply loads as bank 0, and the
orchestrator re-clamps against the live snapshot anyway.

Same privacy discipline as the server's token file: a directory this module
creates is born ``0700``, the state file is written ``0600`` via a same-
directory temp file and atomic rename, and a pre-existing parent directory
is never chmodded. Failing to persist is logged and survived — losing a bank
preference must never take the board down.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

_LOG = logging.getLogger("ghost_deck.mac.bankstate")


def default_bank_state_path() -> Path:
    """Production location: XDG state dir, never under ``~/.hermes``."""
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "ghost-deck" / "mac-bank.json"


class BankStore:
    """Load/persist the chosen bank index at one private path."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> int:
        """The persisted bank, or 0 for anything missing or implausible."""
        try:
            raw = self._path.read_text("utf-8")
        except OSError:
            return 0
        try:
            data = json.loads(raw)
        except ValueError:
            return 0
        if not isinstance(data, dict):
            return 0
        bank = data.get("bank")
        if isinstance(bank, bool) or not isinstance(bank, int) or bank < 0:
            return 0
        return bank

    def save(self, bank: int) -> None:
        """Persist ``bank`` atomically. Failure is logged, never raised."""
        try:
            directory = self._path.parent
            try:
                directory.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                pass
            else:
                os.chmod(directory, 0o700)
            tmp = self._path.with_name(self._path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps({"bank": bank}).encode("ascii"))
            finally:
                os.close(fd)
            os.replace(tmp, self._path)
        except OSError:
            _LOG.warning("could not persist bank %d; continuing", bank)
