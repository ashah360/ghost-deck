"""Supervised OpenSSH local forward: the Mac's only path to the Linux server.

The Mac client speaks plain loopback HTTP with a bearer token, so in
production the loopback port must be the local end of an SSH forward to the
serving host. This module owns exactly that: one ``/usr/bin/ssh`` child per
connection attempt, spawned from an argument list (never a shell), restricted
to a loopback-bound ``-L`` local forward, supervised with bounded exponential
backoff, and reaped deterministically on shutdown so no orphan tunnel can
outlive the client.

Scope discipline:

- The destination is validated against a narrow ``[user@]hostname`` shape
  before an argv is ever built. Whitespace, control characters, a leading
  dash, URI syntax (``ssh://``), ``host:port`` colons, and anything that
  could read as an ssh option are rejected outright, and the destination is
  additionally placed after ``--`` so it can never be parsed as an option.
- The forward binds ``127.0.0.1`` explicitly on both ends. There is no
  ``-g``/GatewayPorts, no remote forward, no agent forwarding.
- ``BatchMode=yes``: the child must fail visibly rather than prompt. Host
  key trust and key auth are a documented one-time interactive step.
- Readiness is a successful TCP connect to the local forwarded port — never
  "the ssh process exists". The snapshot feed may start immediately and
  simply stays in its amber reconnect loop until the probe proves the port.
- No secrets appear in argv or logs: ssh authenticates with the user's key
  material, and the bearer token never touches this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from enum import StrEnum
from typing import Protocol

_LOG = logging.getLogger("ghost_deck.mac.tunnel")

#: macOS ships OpenSSH here; an explicit absolute path keeps launchd runs
#: independent of PATH.
SSH_EXECUTABLE = "/usr/bin/ssh"

#: Respawn backoff: 0.5 s doubling to a 30 s ceiling, reset once the forward
#: has actually proven ready.
BACKOFF_INITIAL = 0.5
BACKOFF_CAP = 30.0
#: Readiness probing cadence and per-attempt connect budget.
PROBE_INTERVAL = 0.5
PROBE_TIMEOUT = 1.0
#: How long a SIGTERM'd child may take to exit before it is killed.
TERMINATE_GRACE = 5.0

#: One conservative OpenSSH destination: optional user, then a hostname of
#: dot-separated LDH labels (which also admits literal IPv4). Everything
#: else — whitespace, control characters, a leading dash, ``ssh://`` URIs,
#: ``host:port`` colons, paths — fails the match and is rejected.
_USER = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DESTINATION_PATTERN = re.compile(rf"(?:{_USER}@)?{_LABEL}(?:\.{_LABEL})*\Z")
_MAX_DESTINATION_LENGTH = 320


def validate_destination(value: str) -> str:
    """``value`` if it is a narrow ``[user@]hostname`` destination.

    Raises :class:`ValueError` otherwise. The accepted shape is deliberately
    smaller than everything OpenSSH could parse: no ``ssh://`` URIs, no
    ``host:port``, no IPv6 literals, no whitespace or control characters,
    and nothing starting with ``-`` that an argv parser could read as an
    option.
    """
    if len(value) > _MAX_DESTINATION_LENGTH or not _DESTINATION_PATTERN.fullmatch(value):
        raise ValueError(
            f"invalid SSH destination {value!r}: expected user@hostname or "
            "hostname (letters, digits, dots, hyphens; no ssh:// URI, port "
            "suffix, whitespace, or option-like syntax)"
        )
    return value


def validate_forward_port(value: int, *, role: str) -> int:
    """``value`` if it is a concrete forwardable port (1-65535)."""
    if isinstance(value, bool) or not 1 <= value <= 65535:
        raise ValueError(f"invalid {role} port {value!r}: must be an integer between 1 and 65535")
    return value


def ssh_argv(
    destination: str,
    local_port: int,
    remote_port: int,
    *,
    ssh_path: str = SSH_EXECUTABLE,
) -> tuple[str, ...]:
    """The exact argv for one supervised forward. Pure and assertable.

    ``-NT``: no remote command, no TTY. ``BatchMode`` forbids prompts,
    ``ExitOnForwardFailure`` turns a dead forward into a visible child exit,
    and the keepalive pair (15 s x 3) bounds how long a silently dead path
    can look alive. Both forward ends bind ``127.0.0.1`` explicitly, and the
    validated destination still goes after ``--``.
    """
    destination = validate_destination(destination)
    local = validate_forward_port(local_port, role="local")
    remote = validate_forward_port(remote_port, role="remote")
    return (
        ssh_path,
        "-NT",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ConnectTimeout=10",
        "-L",
        f"127.0.0.1:{local}:127.0.0.1:{remote}",
        "--",
        destination,
    )


class TunnelState(StrEnum):
    """The supervisor's whole vocabulary; the health file re-emits it."""

    STARTING = "starting"
    UP = "up"
    DOWN = "down"
    STOPPED = "stopped"


class TunnelChild(Protocol):
    """The slice of an asyncio subprocess the supervisor touches."""

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


async def _spawn_ssh(argv: Sequence[str]) -> TunnelChild:
    """Spawn ssh from an argument list; stderr inherits the client's log."""
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
    )


async def probe_local_port(port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """One readiness attempt: can the local forwarded port accept a TCP connect?"""
    try:
        async with asyncio.timeout(timeout):
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


class SshTunnel:
    """One supervised local forward. Construct, run as a task, ``stop()``.

    The supervisor loop spawns the child, probes the local port until it
    accepts a connection (state ``up``), then waits for the child to exit.
    Any exit while not stopping is state ``down`` with a non-secret error
    string, followed by bounded exponential backoff and a respawn. ``stop``
    (or task cancellation) terminates the child, waits boundedly, escalates
    to SIGKILL if needed, and always reaps — ending in state ``stopped``.
    """

    def __init__(
        self,
        *,
        destination: str,
        local_port: int,
        remote_port: int,
        ssh_path: str = SSH_EXECUTABLE,
        on_state: Callable[[TunnelState], None] | None = None,
        spawn: Callable[[Sequence[str]], Awaitable[TunnelChild]] = _spawn_ssh,
        probe: Callable[[], Awaitable[bool]] | None = None,
        probe_interval: float = PROBE_INTERVAL,
        backoff_initial: float = BACKOFF_INITIAL,
        backoff_cap: float = BACKOFF_CAP,
        terminate_grace: float = TERMINATE_GRACE,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._argv = ssh_argv(destination, local_port, remote_port, ssh_path=ssh_path)
        self._local_port = local_port
        self._on_state = on_state
        self._spawn = spawn
        self._probe = probe if probe is not None else self._probe_once
        self._probe_interval = probe_interval
        self._backoff_initial = backoff_initial
        self._backoff_cap = backoff_cap
        self._terminate_grace = terminate_grace
        self._sleep = sleep if sleep is not None else self._interruptible_sleep
        self._state = TunnelState.STARTING
        self._last_error: str | None = None
        self._notified: tuple[TunnelState, str | None] | None = None
        self._child: TunnelChild | None = None
        self._failures = 0
        self._stop_requested = asyncio.Event()
        self._running = False
        self._terminal = asyncio.Event()

    @property
    def state(self) -> TunnelState:
        return self._state

    @property
    def last_error(self) -> str | None:
        """The last non-secret failure description (exit code or spawn error)."""
        return self._last_error

    @property
    def argv(self) -> tuple[str, ...]:
        return self._argv

    # -- lifecycle ---------------------------------------------------------------

    async def run(self) -> None:
        """Supervise until :meth:`stop`; always leaves no child behind."""
        self._running = True
        try:
            while not self._stop_requested.is_set():
                self._set_state(TunnelState.STARTING)
                child = await self._spawn_once()
                if child is not None:
                    self._child = child
                if self._stop_requested.is_set():
                    # stop() may have begun while the spawn was in flight and
                    # found no child to reap; a child that raced into
                    # existence is reaped in the finally below, before the
                    # terminal event releases stop().
                    break
                if child is None:
                    await self._backoff()
                    continue
                code = await self._watch(child)
                self._child = None
                if self._stop_requested.is_set():
                    break
                self._last_error = f"ssh exited with code {code}"
                _LOG.warning("tunnel down: ssh exited with code %d", code)
                self._set_state(TunnelState.DOWN)
                await self._backoff()
        finally:
            # Reached on stop and on task cancellation alike: the child is
            # terminated, escalated, and reaped before the state goes
            # stopped — and the terminal event fires even if reaping raises,
            # so stop() can never wait forever.
            try:
                await self._reap()
            finally:
                self._set_state(TunnelState.STOPPED)
                self._terminal.set()

    async def stop(self) -> None:
        """Graceful shutdown: SIGTERM, bounded wait, SIGKILL, reap.

        Linearizable against the supervisor loop: after requesting the stop
        and reaping any currently-known child, this waits for :meth:`run`
        to reach its terminal state, so a spawn that was in flight when the
        stop began cannot leave a surviving child or a late ``up``
        transition behind. Does not return until the supervisor is done.
        """
        self._stop_requested.set()
        await self._reap()
        if self._running:
            await self._terminal.wait()

    # -- one child lifetime ------------------------------------------------------

    async def _spawn_once(self) -> TunnelChild | None:
        try:
            return await self._spawn(self._argv)
        except OSError as exc:
            self._last_error = f"spawn-failed ({type(exc).__name__})"
            _LOG.error("could not spawn ssh: %s", exc)
            self._set_state(TunnelState.DOWN)
            return None

    async def _watch(self, child: TunnelChild) -> int:
        """Probe until ready, mark up, then wait out the child's lifetime."""
        wait_task = asyncio.create_task(child.wait(), name="deck-tunnel-wait")
        probe_task = asyncio.create_task(self._probe_until_ready(), name="deck-tunnel-probe")
        try:
            done, _pending = await asyncio.wait(
                {wait_task, probe_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if (
                probe_task in done
                and wait_task not in done
                # A stop that began at any await boundary wins: never
                # publish `up` once shutdown is underway.
                and not self._stop_requested.is_set()
            ):
                self._failures = 0
                self._last_error = None
                _LOG.info("tunnel up: local port %d accepts connections", self._local_port)
                self._set_state(TunnelState.UP)
            return await wait_task
        finally:
            probe_task.cancel()
            await asyncio.gather(probe_task, return_exceptions=True)
            if not wait_task.done():
                wait_task.cancel()
                await asyncio.gather(wait_task, return_exceptions=True)

    async def _probe_until_ready(self) -> None:
        while not await self._probe():
            await asyncio.sleep(self._probe_interval)

    async def _probe_once(self) -> bool:
        return await probe_local_port(self._local_port)

    async def _reap(self) -> None:
        """Terminate and reap the current child, escalating boundedly."""
        child = self._child
        self._child = None
        if child is None or child.returncode is not None:
            return
        child.terminate()
        try:
            async with asyncio.timeout(self._terminate_grace):
                await child.wait()
        except TimeoutError:
            _LOG.warning("ssh ignored SIGTERM for %.1fs; killing", self._terminate_grace)
            child.kill()
            await child.wait()

    # -- plumbing ----------------------------------------------------------------

    async def _backoff(self) -> None:
        delay = min(self._backoff_cap, self._backoff_initial * (2 ** min(self._failures, 16)))
        self._failures += 1
        await self._sleep(delay)

    async def _interruptible_sleep(self, delay: float) -> None:
        """Backoff sleep that ``stop()`` can cut short."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_requested.wait(), delay)

    def _set_state(self, state: TunnelState) -> None:
        self._state = state
        snapshot = (state, self._last_error)
        if snapshot == self._notified:
            return
        self._notified = snapshot
        if self._on_state is None:
            return
        try:
            self._on_state(state)
        except Exception:
            _LOG.exception("tunnel state callback failed")
