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
    anything but macOS, before any hardware or network write. With
    ``--ssh-destination`` it also supervises the OpenSSH local forward that
    carries the loopback API, and it always publishes a small health file
    for the watchdog.

``mac doctor``
    Read-only environment checks for the Mac install. Reports and exits;
    never creates, repairs, or writes anything.

``mac-menubar``
    The independent menu-bar watchdog: polls the health file and turns
    visibly unhealthy when the controller dies. Separate process by design.

``install-mac``
    Render one of the two Mac LaunchAgent plists with explicit paths.
    ``--dry-run`` only — like ``install-server``, this command never
    mutates the machine.

The state database, the token file, and the health file are refused under
``~/.hermes`` — Ghost Deck never writes there.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shlex
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from .auth import TokenFileError, default_token_path, ensure_token, read_token
from .launchd import (
    CLIENT_LABEL,
    MENUBAR_LABEL,
    default_agent_path,
    default_log_dir,
    render_client_plist,
    render_menubar_plist,
)
from .lifecycle import sweep
from .mac.health import default_health_path, ghost_deck_support_dir
from .mac.tunnel import validate_destination, validate_forward_port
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


def _forward_port(value: str) -> int:
    """A concrete forward port: 1-65535, never 0 (a forward needs a real port)."""
    try:
        return validate_forward_port(int(value), role="forward")
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid port {value!r}: must be an integer between 1 and 65535"
        ) from None


def _ssh_destination(value: str) -> str:
    try:
        return validate_destination(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _url_port(url: str) -> int:
    """The explicit or implied (http, 80) port of a validated server URL."""
    port = urlsplit(url).port
    return port if port is not None else 80


def _default_mac_token_path() -> Path:
    """Where the Mac install copies the server's token (see README)."""
    return ghost_deck_support_dir() / "server-token"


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
    mac.set_defaults(mac_command=None)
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
        f"(default: {_default_mac_token_path()})",
    )
    mac.add_argument(
        "--stale-after",
        type=_interval,
        default=_DEFAULT_MAC_STALE_AFTER,
        help="seconds without a snapshot or heartbeat before the feed is "
        f"considered stale (default: {_DEFAULT_MAC_STALE_AFTER:g})",
    )
    mac.add_argument(
        "--health-file",
        type=Path,
        default=None,
        help="where the client publishes its health document for the "
        f"menu-bar watchdog (default: {default_health_path()})",
    )
    mac.add_argument(
        "--ssh-destination",
        type=_ssh_destination,
        default=None,
        help="user@hostname of the serving box; when given, the client "
        "supervises an OpenSSH local forward to the server's loopback port "
        "(default: none — the loopback forward is managed manually)",
    )
    mac.add_argument(
        "--ssh-local-port",
        type=_forward_port,
        default=None,
        help="local end of the supervised forward; must match the "
        "--server-url port (default: the --server-url port)",
    )
    mac.add_argument(
        "--ssh-remote-port",
        type=_forward_port,
        default=None,
        help=f"the server's loopback port on the serving box (default: {DEFAULT_PORT})",
    )
    mac_commands = mac.add_subparsers(dest="mac_command")
    doctor = mac_commands.add_parser(
        "doctor",
        help="read-only checks of the Mac install; reports and exits, never fixes",
    )
    # These options share their destinations with the parent ``mac`` parser
    # (both positions are supported). SUPPRESS is essential: argparse copies
    # a subparser's parsed namespace over the parent's, so a plain default
    # here would silently discard an explicit value given before "doctor".
    doctor.add_argument(
        "--server-url",
        type=_server_url,
        default=argparse.SUPPRESS,
        help="loopback URL whose port is probed for a live forward "
        f"(default: {DEFAULT_MAC_SERVER_URL})",
    )
    doctor.add_argument(
        "--token-file",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"token file to inspect (default: {_default_mac_token_path()})",
    )
    doctor.add_argument(
        "--health-file",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"health file to inspect (default: {default_health_path()})",
    )

    menubar = commands.add_parser(
        "mac-menubar",
        help="independent menu-bar watchdog over the Mac health file (macOS only)",
    )
    menubar.add_argument(
        "--health-file",
        type=Path,
        default=None,
        help=f"health file written by ghost-deck mac (default: {default_health_path()})",
    )

    install_mac = commands.add_parser(
        "install-mac",
        help="render one Mac LaunchAgent plist (--dry-run only; never writes)",
    )
    install_mac.add_argument(
        "--component",
        choices=("client", "menubar"),
        required=True,
        help="which LaunchAgent to render",
    )
    install_mac.add_argument(
        "--executable",
        type=Path,
        default=None,
        help="absolute path to the ghost-deck executable (default: auto-detected)",
    )
    install_mac.add_argument(
        "--server-url",
        type=_server_url,
        default=DEFAULT_MAC_SERVER_URL,
        help=f"loopback URL baked into the client agent (default: {DEFAULT_MAC_SERVER_URL})",
    )
    install_mac.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="token file path baked into the client agent — the path only, "
        f"never the token value (default: {_default_mac_token_path()})",
    )
    install_mac.add_argument(
        "--health-file",
        type=Path,
        default=None,
        help=f"health file path baked into both agents (default: {default_health_path()})",
    )
    install_mac.add_argument(
        "--ssh-destination",
        type=_ssh_destination,
        default=None,
        help="user@hostname baked into the client agent (required for --component client)",
    )
    install_mac.add_argument(
        "--ssh-local-port",
        type=_forward_port,
        default=None,
        help="local forward port; must match the --server-url port "
        "(default: the --server-url port)",
    )
    install_mac.add_argument(
        "--ssh-remote-port",
        type=_forward_port,
        default=None,
        help=f"the server's loopback port on the serving box (default: {DEFAULT_PORT})",
    )
    install_mac.add_argument(
        "--dry-run",
        action="store_true",
        help="print the rendered plist and intended paths without writing anything",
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
    # Pure argument validation first, so misuse is reported identically on
    # every platform — before the macOS guard and before any side effect.
    health_path: Path = args.health_file if args.health_file is not None else default_health_path()
    if _is_under_hermes(health_path):
        return _fail("refusing to write the health file under ~/.hermes")
    if args.ssh_destination is None:
        # Without a destination the manual-loopback behaviour is preserved
        # exactly; forward ports would silently do nothing, so refuse them.
        if args.ssh_local_port is not None or args.ssh_remote_port is not None:
            return _fail("--ssh-local-port and --ssh-remote-port require --ssh-destination")
        local_port: int | None = None
        remote_port: int | None = None
    else:
        url_port = _url_port(args.server_url)
        local_port = args.ssh_local_port if args.ssh_local_port is not None else url_port
        remote_port = args.ssh_remote_port if args.ssh_remote_port is not None else DEFAULT_PORT
        if local_port != url_port:
            return _fail(
                f"--ssh-local-port {local_port} does not match the --server-url "
                f"port {url_port}; the client only ever talks to the local end "
                "of its own forward"
            )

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
    from .mac.health import HealthPublisher, HealthWriter, TunnelHealth
    from .mac.tunnel import SshTunnel, TunnelState

    token_path: Path = args.token_file if args.token_file is not None else _default_mac_token_path()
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

    publisher = HealthPublisher(
        HealthWriter(health_path),
        tunnel=TunnelHealth.DISABLED if args.ssh_destination is None else TunnelHealth.STARTING,
    )
    tunnel: SshTunnel | None = None
    if args.ssh_destination is not None:
        assert local_port is not None and remote_port is not None

        def _tunnel_state(state: TunnelState) -> None:
            assert tunnel is not None
            publisher.set_tunnel(state, error=tunnel.last_error)

        tunnel = SshTunnel(
            destination=args.ssh_destination,
            local_port=local_port,
            remote_port=remote_port,
            on_state=_tunnel_state,
        )
    return asyncio.run(
        run_mac_until_signal(
            server_url=args.server_url,
            token=token,
            seam=seam,
            bank_store=BankStore(default_bank_state_path()),
            stale_after=args.stale_after,
            health=publisher,
            tunnel=tunnel,
        )
    )


def _cmd_mac_doctor(args: argparse.Namespace) -> int:
    from .mac.doctor import format_report, run_doctor

    token_path: Path = args.token_file if args.token_file is not None else _default_mac_token_path()
    health_path: Path = args.health_file if args.health_file is not None else default_health_path()
    checks = run_doctor(
        token_file=token_path,
        health_file=health_path,
        local_port=_url_port(args.server_url),
    )
    print(format_report(checks))
    return 0 if all(check.ok for check in checks) else 1


def _cmd_mac_menubar(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        return _fail(
            "ghost-deck mac-menubar draws a macOS status item and cannot run "
            f"on {sys.platform}; run it on the Mac"
        )
    # rumps (and through it Cocoa) is imported lazily inside load_rumps_ui,
    # after the platform guard and before any other side effect.
    from .mac.menubar import MenuBarDependencyError, load_rumps_ui, run_menubar

    health_path: Path = args.health_file if args.health_file is not None else default_health_path()
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        ui = load_rumps_ui()
    except MenuBarDependencyError as exc:
        return _fail(str(exc))
    return run_menubar(ui, health_path)


def _cmd_install_mac(args: argparse.Namespace) -> int:
    if not args.dry_run:
        return _fail(
            "install-mac never mutates the machine in this build; rerun with "
            "--dry-run and install the printed plist manually (see README)"
        )
    executable: Path | None = args.executable if args.executable is not None else None
    if executable is None:
        executable = _find_executable()
    if executable is None:
        return _fail("cannot locate the ghost-deck executable; pass --executable /abs/path")
    token_path: Path = args.token_file if args.token_file is not None else _default_mac_token_path()
    health_path: Path = args.health_file if args.health_file is not None else default_health_path()
    log_dir = default_log_dir()

    if args.component == "client":
        if args.ssh_destination is None:
            return _fail(
                "the client LaunchAgent always reaches the server through the "
                "supervised SSH forward; pass --ssh-destination USER@HOST"
            )
        url_port = _url_port(args.server_url)
        local_port = args.ssh_local_port if args.ssh_local_port is not None else url_port
        remote_port = args.ssh_remote_port if args.ssh_remote_port is not None else DEFAULT_PORT
        if local_port != url_port:
            return _fail(
                f"--ssh-local-port {local_port} does not match the --server-url "
                f"port {url_port}; the client only ever talks to the local end "
                "of its own forward"
            )
        label = CLIENT_LABEL
        try:
            plist = render_client_plist(
                executable=executable.resolve(),
                server_url=args.server_url,
                token_file=token_path.resolve(),
                health_file=health_path.resolve(),
                ssh_destination=args.ssh_destination,
                ssh_local_port=local_port,
                ssh_remote_port=remote_port,
                log_dir=log_dir,
            )
        except ValueError as exc:
            return _fail(str(exc))
    else:
        if (
            args.ssh_destination is not None
            or args.ssh_local_port is not None
            or args.ssh_remote_port is not None
        ):
            return _fail("--ssh-destination and forward ports apply only to --component client")
        label = MENUBAR_LABEL
        try:
            plist = render_menubar_plist(
                executable=executable.resolve(),
                health_file=health_path.resolve(),
                log_dir=log_dir,
            )
        except ValueError as exc:
            return _fail(str(exc))

    target = default_agent_path(label)
    print("# dry run: nothing was written", file=sys.stderr)
    print(f"# intended plist path: {target}", file=sys.stderr)
    print("# install manually:", file=sys.stderr)
    print(
        f"#   mkdir -p {shlex.quote(str(target.parent))} {shlex.quote(str(log_dir))}",
        file=sys.stderr,
    )
    print(
        f"#   ghost-deck install-mac --dry-run --component {args.component} ... "
        f"> {shlex.quote(str(target))}",
        file=sys.stderr,
    )
    print(f"#   launchctl bootstrap gui/$UID {shlex.quote(str(target))}", file=sys.stderr)
    sys.stdout.write(plist)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "snapshot":
        return _cmd_snapshot(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "mac":
        if args.mac_command == "doctor":
            return _cmd_mac_doctor(args)
        return _cmd_mac(args)
    if args.command == "mac-menubar":
        return _cmd_mac_menubar(args)
    if args.command == "install-mac":
        return _cmd_install_mac(args)
    assert args.command == "install-server"
    return _cmd_install_server(args)


if __name__ == "__main__":
    raise SystemExit(main())
