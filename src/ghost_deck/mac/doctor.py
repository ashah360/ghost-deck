"""``ghost-deck mac doctor``: narrow read-only environment checks.

Seven checks, each answering one question an operator would otherwise chase
by hand: is this macOS, is the executable resolvable for launchd, is the
token file present and private, is OpenSSH where the tunnel expects it, is
the controller alive per its health document (running with a fresh
heartbeat, judged by the watchdog's own rules), does the local forwarded
port accept a connection, and does FreeMicro import.

Strictly read-only by design: no directory is created, no permission is
"repaired", no dialog is clicked, nothing is written. The command reports
and exits — fixing anything is the operator's decision.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..auth import TokenFileError, read_token
from .tunnel import SSH_EXECUTABLE

#: One connect attempt against the local forward; longer would make the
#: doctor feel hung, shorter would flake on a loaded machine.
PORT_PROBE_TIMEOUT = 1.0


@dataclass(frozen=True)
class DoctorCheck:
    """One named check outcome. ``detail`` is always operator-safe."""

    name: str
    ok: bool
    detail: str


def _check_platform(platform: str) -> DoctorCheck:
    ok = platform == "darwin"
    detail = "macOS (darwin)" if ok else f"{platform} (ghost-deck mac requires macOS)"
    return DoctorCheck("platform", ok, detail)


def _check_executable() -> DoctorCheck:
    located = shutil.which("ghost-deck")
    if located is None:
        return DoctorCheck(
            "executable",
            False,
            "ghost-deck is not on PATH; launchd agents need its absolute path",
        )
    return DoctorCheck("executable", True, str(Path(located).resolve()))


def _check_token(token_file: Path) -> DoctorCheck:
    try:
        mode = token_file.stat().st_mode
    except OSError:
        return DoctorCheck(
            "token file",
            False,
            f"{token_file} is missing; copy the server's token file (see README)",
        )
    if not stat.S_ISREG(mode):
        return DoctorCheck("token file", False, f"{token_file} is not a regular file")
    if mode & 0o077:
        return DoctorCheck(
            "token file",
            False,
            f"{token_file} is readable by group/other (mode {stat.S_IMODE(mode):04o}); "
            "chmod 600 it",
        )
    try:
        read_token(token_file)
    except (TokenFileError, OSError) as exc:
        return DoctorCheck("token file", False, str(exc))
    return DoctorCheck("token file", True, f"{token_file} (mode 0600, token shape valid)")


def _check_ssh(ssh_path: str) -> DoctorCheck:
    if os.access(ssh_path, os.X_OK):
        return DoctorCheck("ssh binary", True, ssh_path)
    return DoctorCheck("ssh binary", False, f"{ssh_path} is missing or not executable")


def _check_health_file(health_file: Path, clock: Callable[[], float]) -> DoctorCheck:
    # The verdict reuses the watchdog's pure model, so the doctor is never
    # more optimistic than the menu bar: OK requires a parseable supported
    # document with a running controller and a fresh heartbeat. A dead
    # controller — missing, malformed, stopped, failed, stale, or a
    # materially future timestamp — fails the check. Degraded feed/pad/
    # tunnel keeps the check OK but is reported accurately in the detail.
    from .menubar import TITLE_DEAD, menu_model, parse_health, read_health_document

    health = parse_health(read_health_document(health_file))
    if health is None:
        return DoctorCheck(
            "health file",
            False,
            f"{health_file} is missing or unreadable; is ghost-deck mac running?",
        )
    model = menu_model(health, clock())
    detail = "; ".join((model.rows[0], model.rows[1], model.rows[2], model.rows[3], model.rows[6]))
    return DoctorCheck("health file", model.title != TITLE_DEAD, f"{health_file}: {detail}")


def _check_local_port(port: int) -> DoctorCheck:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=PORT_PROBE_TIMEOUT):
            pass
    except OSError:
        return DoctorCheck(
            "local port",
            False,
            f"127.0.0.1:{port} refused a connection; the SSH forward (or a local server) is not up",
        )
    return DoctorCheck("local port", True, f"127.0.0.1:{port} accepts connections")


def _check_freemicro() -> DoctorCheck:
    from .hardware import MacDependencyError, load_freemicro_seam

    try:
        load_freemicro_seam()
    except MacDependencyError as exc:
        return DoctorCheck("freemicro", False, str(exc))
    except Exception as exc:  # platform-specific import failure, still a finding
        return DoctorCheck("freemicro", False, f"import failed: {type(exc).__name__}")
    return DoctorCheck("freemicro", True, "importable")


def run_doctor(
    *,
    token_file: Path,
    health_file: Path,
    local_port: int,
    ssh_path: str = SSH_EXECUTABLE,
    platform: str = sys.platform,
    clock: Callable[[], float] = time.time,
) -> list[DoctorCheck]:
    """All checks, always in the same order, never mutating anything."""
    return [
        _check_platform(platform),
        _check_executable(),
        _check_token(token_file),
        _check_ssh(ssh_path),
        _check_health_file(health_file, clock),
        _check_local_port(local_port),
        _check_freemicro(),
    ]


def format_report(checks: list[DoctorCheck]) -> str:
    """A stable, plain-text report; one line per check."""
    lines = []
    for check in checks:
        verdict = "ok  " if check.ok else "FAIL"
        lines.append(f"{verdict}  {check.name}: {check.detail}")
    return "\n".join(lines)
