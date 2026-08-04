"""Ghost Deck command line.

``snapshot``
    One-shot smoke surface: read the ghost_cursor registry (read-only),
    reconcile into the Deck's own SQLite database, run one retention sweep,
    print the sanitized snapshot as JSON.

``serve``
    The long-lived sidecar: one process owns one store, polls the registry
    at a restrained cadence, and serves the authenticated snapshot API on
    ``127.0.0.1`` only.

``install-server``
    Render the systemd user unit with explicit paths. ``--dry-run`` only —
    this command never mutates the machine; installation is two documented
    shell commands (see README).

``mac``
    The macOS renderer: consume authenticated snapshots over SSE and drive
    the Codex Micro's six Agent Keys through FreeMicro. Refuses to start on
    anything but macOS, before any hardware or network write.

The state database and the token file are refused under ``~/.hermes`` —
Ghost Deck never writes there.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from .auth import TokenFileError, default_token_path, ensure_token, read_token
from .lifecycle import sweep
from .reconcile import reconcile
from .registry import default_registry_path, load_registry
from .server import (
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SWEEP_INTERVAL,
    serve_until_signal,
)
from .snapshot import build_snapshot
from .store import DeckStore, default_state_path
from .systemd import default_unit_install_path, render_unit

_MAX_INTERVAL_SECONDS = 3600.0

DEFAULT_MAC_SERVER_URL = "http://127.0.0.1:8642"
_DEFAULT_MAC_STALE_AFTER = 45.0

#: The only hosts a Mac-client URL may name. The client speaks plain HTTP
#: and carries a bearer token on every request, so v1 restricts it to the
#: local end of the SSH forward — never a remote host in cleartext.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _server_url(value: str) -> str:
    """A plain-HTTP loopback base URL, and nothing else.

    Rejected outright: any non-loopback host (the bearer token must never
    cross the network in cleartext), non-``http`` schemes (no TLS
    abstractions in this slice), userinfo/query/fragment, a non-root path,
    invalid or out-of-range ports, and port 0 (not a client destination).
    """
    try:
        parts = urlsplit(value)
        port = parts.port  # raises ValueError for :99999 or non-numeric ports
    except ValueError:
        parts = None
        port = None
    host = parts.hostname if parts is not None else None
    if (
        parts is None
        or parts.scheme != "http"
        or host is None
        or host not in _LOOPBACK_HOSTS
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
        or port == 0
    ):
        raise argparse.ArgumentTypeError(
            f"invalid server URL {value!r}: the Mac client speaks plain HTTP "
            "to the local end of an SSH forward only — use "
            "http://127.0.0.1:<port>, http://localhost:<port>, or "
            "http://[::1]:<port> with no path, userinfo, query, or fragment"
        )
    return value.rstrip("/")


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(
            f"invalid port {value!r}: must be an integer between 1 and 65535, "
            "or 0 to bind an ephemeral port (logged at startup)"
        )
    return port


def _interval(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not 0 < seconds <= _MAX_INTERVAL_SECONDS:
        raise argparse.ArgumentTypeError(
            f"invalid interval {value!r}: must be a number of seconds greater "
            f"than 0 and at most {_MAX_INTERVAL_SECONDS:g}"
        )
    return seconds


def _add_path_options(parser: argparse.ArgumentParser, *, token: bool) -> None:
    parser.add_argument(
        "--registry",
        type=Path,
        default=None,
        help=f"ghost_cursor handles file, read-only (default: {default_registry_path()})",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help=f"Ghost Deck SQLite database (default: {default_state_path()})",
    )
    if token:
        parser.add_argument(
            "--token-file",
            type=Path,
            default=None,
            help=f"API bearer token file (default: {default_token_path()})",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ghost-deck", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    snapshot = commands.add_parser(
        "snapshot",
        help="read registry, reconcile Deck state, print sanitized snapshot JSON",
    )
    _add_path_options(snapshot, token=False)

    serve = commands.add_parser(
        "serve",
        help="run the loopback snapshot API sidecar",
    )
    _add_path_options(serve, token=True)
    serve.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"loopback port; 0 binds an ephemeral port (default: {DEFAULT_PORT})",
    )
    serve.add_argument(
        "--poll-interval",
        type=_interval,
        default=DEFAULT_POLL_INTERVAL,
        help=f"registry poll cadence in seconds (default: {DEFAULT_POLL_INTERVAL:g})",
    )
    serve.add_argument(
        "--sweep-interval",
        type=_interval,
        default=DEFAULT_SWEEP_INTERVAL,
        help=f"retention sweep cadence in seconds (default: {DEFAULT_SWEEP_INTERVAL:g})",
    )
    serve.add_argument(
        "--heartbeat-interval",
        type=_interval,
        default=DEFAULT_HEARTBEAT_INTERVAL,
        help=f"SSE heartbeat comment cadence in seconds (default: {DEFAULT_HEARTBEAT_INTERVAL:g})",
    )

    install = commands.add_parser(
        "install-server",
        help="render the systemd user unit (--dry-run only; never writes)",
    )
    _add_path_options(install, token=True)
    install.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"loopback port baked into the unit (default: {DEFAULT_PORT})",
    )
    install.add_argument(
        "--executable",
        type=Path,
        default=None,
        help="absolute path to the ghost-deck executable (default: auto-detected)",
    )
    install.add_argument(
        "--dry-run",
        action="store_true",
        help="print the rendered unit and intended paths without writing anything",
    )

    mac = commands.add_parser(
        "mac",
        help="drive the Codex Micro from server snapshots (macOS only)",
    )
    mac.add_argument(
        "--server-url",
        type=_server_url,
        default=DEFAULT_MAC_SERVER_URL,
        help="snapshot API base URL; plain HTTP on loopback only — the local "
        f"end of the SSH forward (default: {DEFAULT_MAC_SERVER_URL})",
    )
    mac.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="API bearer token file copied from the serving host "
        f"(default: {default_token_path()})",
    )
    mac.add_argument(
        "--stale-after",
        type=_interval,
        default=_DEFAULT_MAC_STALE_AFTER,
        help="seconds without a snapshot or heartbeat before the feed is "
        f"considered stale (default: {_DEFAULT_MAC_STALE_AFTER:g})",
    )
    return parser


def _fail(message: str) -> int:
    print(f"ghost-deck: {message}", file=sys.stderr)
    return 2


def _is_under_hermes(path: Path) -> bool:
    hermes_root = (Path.home() / ".hermes").resolve()
    return path.resolve().is_relative_to(hermes_root)


def _cmd_snapshot(args: argparse.Namespace) -> int:
    registry_path: Path = args.registry if args.registry is not None else default_registry_path()
    state_path: Path = args.state if args.state is not None else default_state_path()

    if _is_under_hermes(state_path):
        return _fail("refusing to write state under ~/.hermes")

    now = time.time()
    read = load_registry(registry_path)
    try:
        store = DeckStore.open(state_path)
    except PermissionError as exc:
        return _fail(str(exc))
    with store:
        reconcile(store, read, now)
        sweep(store, now)
        print(build_snapshot(store, now).model_dump_json(indent=2))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    registry_path: Path = args.registry if args.registry is not None else default_registry_path()
    state_path: Path = args.state if args.state is not None else default_state_path()
    token_path: Path = args.token_file if args.token_file is not None else default_token_path()

    if _is_under_hermes(state_path):
        return _fail("refusing to write state under ~/.hermes")
    if _is_under_hermes(token_path):
        return _fail("refusing to write the token file under ~/.hermes")

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        token = ensure_token(token_path)
    except (TokenFileError, OSError) as exc:
        return _fail(str(exc))
    try:
        store = DeckStore.open(state_path)
    except PermissionError as exc:
        return _fail(str(exc))
    try:
        return asyncio.run(
            serve_until_signal(
                store=store,
                registry_path=registry_path,
                token=token,
                port=args.port,
                poll_interval=args.poll_interval,
                sweep_interval=args.sweep_interval,
                heartbeat=args.heartbeat_interval,
            )
        )
    except OSError as exc:
        # Typically a failed bind (port already in use); startup cleanup has
        # already run, so report it actionably instead of a traceback.
        return _fail(str(exc))
    finally:
        store.close()


def _find_executable() -> Path | None:
    located = shutil.which("ghost-deck")
    if located is not None:
        return Path(located).resolve()
    argv0 = Path(sys.argv[0])
    if argv0.name == "ghost-deck" and argv0.exists():
        return argv0.resolve()
    return None


def _cmd_install_server(args: argparse.Namespace) -> int:
    if not args.dry_run:
        return _fail(
            "install-server never mutates the machine in this build; rerun with "
            "--dry-run and install the printed unit manually (see README)"
        )
    executable: Path | None = args.executable if args.executable is not None else None
    if executable is None:
        executable = _find_executable()
    if executable is None:
        return _fail("cannot locate the ghost-deck executable; pass --executable /abs/path")

    registry_path: Path = args.registry if args.registry is not None else default_registry_path()
    state_path: Path = args.state if args.state is not None else default_state_path()
    token_path: Path = args.token_file if args.token_file is not None else default_token_path()
    try:
        unit = render_unit(
            executable=executable.resolve(),
            registry=registry_path.resolve(),
            state=state_path.resolve(),
            token_file=token_path.resolve(),
            port=args.port,
        )
    except ValueError as exc:
        return _fail(str(exc))
    target = default_unit_install_path()
    print("# dry run: nothing was written", file=sys.stderr)
    print(f"# intended unit path: {target}", file=sys.stderr)
    print("# install manually:", file=sys.stderr)
    print(f"#   mkdir -p {target.parent}", file=sys.stderr)
    print(f"#   ghost-deck install-server --dry-run > {target}", file=sys.stderr)
    print(
        "#   systemctl --user daemon-reload && systemctl --user enable --now ghost-deck.service",
        file=sys.stderr,
    )
    sys.stdout.write(unit)
    return 0


def _cmd_mac(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        return _fail(
            "ghost-deck mac drives the Codex Micro through macOS IOKit and "
            f"cannot run on {sys.platform}; run it on the Mac"
        )
    # Imported here so the platform guard above is the only gate this module
    # adds; FreeMicro itself is imported lazily inside load_freemicro_seam.
    from .mac.app import run_mac_until_signal
    from .mac.bankstate import BankStore, default_bank_state_path
    from .mac.hardware import MacDependencyError, load_freemicro_seam

    token_path: Path = args.token_file if args.token_file is not None else default_token_path()
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        token = read_token(token_path)
    except (TokenFileError, OSError) as exc:
        return _fail(str(exc))
    try:
        seam = load_freemicro_seam()
    except MacDependencyError as exc:
        return _fail(str(exc))
    return asyncio.run(
        run_mac_until_signal(
            server_url=args.server_url,
            token=token,
            seam=seam,
            bank_store=BankStore(default_bank_state_path()),
            stale_after=args.stale_after,
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "snapshot":
        return _cmd_snapshot(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "mac":
        return _cmd_mac(args)
    assert args.command == "install-server"
    return _cmd_install_server(args)


if __name__ == "__main__":
    raise SystemExit(main())
