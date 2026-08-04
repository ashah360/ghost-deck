"""Systemd user-unit rendering. Repo/packaging artifacts only — no installer.

Phase 2 deliberately ships the smaller maintainable form: a checked-in unit
template (packaged as ``ghost_deck/data/ghost-deck.service``) plus a
``ghost-deck install-server --dry-run`` command that renders it with explicit
absolute paths and prints where it *would* go. Nothing here ever writes to
the machine; installation is two documented shell commands (see README).

The unit carries no ``After=``/``Requires=``/``Wants=`` on any Ghost/Hermes
unit: the sidecar must keep serving last-good state across gateway restarts
and be restartable on its own.
"""

from __future__ import annotations

import os
from importlib.resources import files
from pathlib import Path
from string import Template

UNIT_NAME = "ghost-deck.service"


def unit_template() -> str:
    """The checked-in unit template, verbatim."""
    return files("ghost_deck").joinpath("data/ghost-deck.service").read_text("utf-8")


def render_unit(
    *,
    executable: Path,
    registry: Path,
    state: Path,
    token_file: Path,
    port: int,
) -> str:
    """The unit with every placeholder substituted by an explicit path."""
    return Template(unit_template()).substitute(
        executable=executable,
        registry=registry,
        state=state,
        token_file=token_file,
        port=port,
    )


def default_unit_install_path() -> Path:
    """Where the rendered unit is meant to live: the user systemd directory."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "systemd" / "user" / UNIT_NAME
