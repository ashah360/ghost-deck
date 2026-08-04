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
import re
from importlib.resources import files
from pathlib import Path
from string import Template

UNIT_NAME = "ghost-deck.service"

#: Arguments matching this need no quoting in an Exec line. Deliberately
#: conservative: anything else gets double-quoted.
_SAFE_ARGUMENT = re.compile(r"[A-Za-z0-9%@+=:,./_-]+\Z")


def quote_argument(value: str) -> str:
    """One systemd Exec-line-safe argument.

    Escapes ``%`` (unit specifiers) and ``$`` (variable expansion), and
    double-quotes anything containing whitespace, quotes, backslashes, or
    other characters outside a conservative safe set, with backslash and
    double quote escaped C-style as systemd's quoted-argument parser expects.
    NUL and newlines cannot be represented in a unit Exec line at all, so
    they are rejected rather than silently producing an invalid unit.
    """
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError(
            f"systemd unit arguments cannot contain NUL or newline characters: {value!r}"
        )
    escaped = value.replace("%", "%%").replace("$", "$$")
    if _SAFE_ARGUMENT.fullmatch(escaped):
        return escaped
    quoted = escaped.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{quoted}"'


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
    """The unit with every placeholder substituted by an explicit, quoted path."""
    return Template(unit_template()).substitute(
        executable=quote_argument(str(executable)),
        registry=quote_argument(str(registry)),
        state=quote_argument(str(state)),
        token_file=quote_argument(str(token_file)),
        port=str(port),
    )


def default_unit_install_path() -> Path:
    """Where the rendered unit is meant to live: the user systemd directory."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "systemd" / "user" / UNIT_NAME
