"""Launchd LaunchAgent rendering. Repo/packaging artifacts only — no installer.

The macOS counterpart of :mod:`ghost_deck.systemd`, with the same shape: two
checked-in plist templates (packaged under ``ghost_deck/data/``) plus a
``ghost-deck install-mac --dry-run`` command that renders one of them with
explicit absolute values and prints where it *would* go. Nothing here ever
writes to the machine; installation is the documented ``launchctl bootstrap``
step in the README.

Two independent agents, deliberately without any launchd ordering between
them or anything else. Both use ``KeepAlive``/``SuccessfulExit=false`` —
restart after a crash or nonzero exit, stay stopped after a deliberate
clean exit:

- ``com.ghost-deck.mac`` runs the client; a deliberate stop must stay
  stopped.
- ``com.ghost-deck.menubar`` runs the watchdog. It outlives the client
  because it is a separate process with its own restart policy, and its
  *Quit Menu Bar* action is honest: a clean quit stays quit until the next
  login or bootstrap instead of being resurrected a second later.

Substituted values are XML-escaped, and control characters (including
newlines and NUL) are rejected outright — a path or destination that cannot
be represented faithfully in plist XML must fail loudly, never produce a
plausible-looking agent. No token value or Cursor credential can appear:
the render functions only ever accept paths, a loopback URL, ports, and a
pre-validated SSH destination.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from string import Template
from xml.sax.saxutils import escape

from .mac.tunnel import validate_destination, validate_forward_port

CLIENT_LABEL = "com.ghost-deck.mac"
MENUBAR_LABEL = "com.ghost-deck.menubar"


def escape_plist_value(value: str) -> str:
    """One XML-escaped ``<string>`` payload, or a loud refusal.

    XML 1.0 cannot carry C0 control characters at all, and even the
    representable whitespace controls (tab, newline, CR) have no business
    in a path, URL, or destination — an agent that silently rendered them
    would run with a corrupted argv. DEL is rejected on the same grounds.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"launchd plist values cannot contain control characters: {value!r}")
    return escape(value)


def _template(name: str) -> str:
    return files("ghost_deck").joinpath(f"data/{name}").read_text("utf-8")


def default_agent_path(label: str) -> Path:
    """Where a rendered agent is meant to live: the user's LaunchAgents."""
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def default_log_dir() -> Path:
    return Path.home() / "Library" / "Logs" / "Ghost Deck"


def render_client_plist(
    *,
    executable: Path,
    server_url: str,
    token_file: Path,
    health_file: Path,
    ssh_destination: str,
    ssh_local_port: int,
    ssh_remote_port: int,
    log_dir: Path,
) -> str:
    """The client LaunchAgent with every placeholder explicitly substituted."""
    validate_destination(ssh_destination)
    validate_forward_port(ssh_local_port, role="local")
    validate_forward_port(ssh_remote_port, role="remote")
    return Template(_template(f"{CLIENT_LABEL}.plist")).substitute(
        executable=escape_plist_value(str(executable)),
        server_url=escape_plist_value(server_url),
        token_file=escape_plist_value(str(token_file)),
        health_file=escape_plist_value(str(health_file)),
        ssh_destination=escape_plist_value(ssh_destination),
        ssh_local_port=str(ssh_local_port),
        ssh_remote_port=str(ssh_remote_port),
        stdout_path=escape_plist_value(str(log_dir / "mac.out.log")),
        stderr_path=escape_plist_value(str(log_dir / "mac.err.log")),
    )


def render_menubar_plist(
    *,
    executable: Path,
    health_file: Path,
    log_dir: Path,
) -> str:
    """The watchdog LaunchAgent with every placeholder explicitly substituted."""
    return Template(_template(f"{MENUBAR_LABEL}.plist")).substitute(
        executable=escape_plist_value(str(executable)),
        health_file=escape_plist_value(str(health_file)),
        stdout_path=escape_plist_value(str(log_dir / "menubar.out.log")),
        stderr_path=escape_plist_value(str(log_dir / "menubar.err.log")),
    )
