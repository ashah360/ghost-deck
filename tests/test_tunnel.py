"""Tunnel supervisor: exact argv, narrow destination, readiness, no orphans."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable, Sequence

import pytest

from ghost_deck.mac.tunnel import (
    SSH_EXECUTABLE,
    SshTunnel,
    TunnelChild,
    TunnelState,
    ssh_argv,
    validate_destination,
    validate_forward_port,
)


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


# -- destination validation -----------------------------------------------------------


@pytest.mark.parametrize(
    "destination",
    [
        "ghost@deck-box",
        "ghost@deck-box.local",
        "deck-box",
        "ghost@192.168.1.10",
        "192.168.1.10",
        "a",
        "user_1@host-1.example.com",
        "user.name@host",
    ],
)
def test_accepts_narrow_openssh_destinations(destination: str) -> None:
    assert validate_destination(destination) == destination


@pytest.mark.parametrize(
    "destination",
    [
        "",
        " ",
        "ghost @host",  # whitespace
        "ghost@host name",
        "ghost@host\tname",
        "ghost@host\nname",  # control characters
        "ghost@host\x00",
        "ghost@host\x1b[31m",
        "-oProxyCommand=evil",  # leading dash / option injection
        "-ghost@host",
        "ghost@-host",
        "ssh://ghost@host",  # URI syntax
        "ssh://ghost@host:22",
        "ghost@host:22",  # port suffix belongs in --ssh-remote-port
        "ghost@host/path",
        "ghost@[::1]",  # IPv6 literals are out of narrow scope
        "ghost@@host",
        "ghost@",
        "@host",
        "ghost@host;rm -rf /",
        "ghost@host$(reboot)",
        "ghost@host`id`",
        "a" * 400,  # over the length cap
    ],
)
def test_rejects_everything_but_narrow_openssh_destinations(destination: str) -> None:
    with pytest.raises(ValueError, match="invalid SSH destination"):
        validate_destination(destination)


@pytest.mark.parametrize("port", [1, 22, 8642, 65535])
def test_accepts_forwardable_ports(port: int) -> None:
    assert validate_forward_port(port, role="local") == port


@pytest.mark.parametrize("port", [0, -1, 65536, 99999, True])
def test_rejects_unforwardable_ports(port: int) -> None:
    with pytest.raises(ValueError, match="port"):
        validate_forward_port(port, role="local")


# -- argv ------------------------------------------------------------------------------


def test_argv_is_exactly_the_supervised_forward_invocation() -> None:
    assert ssh_argv("ghost@deck-box", 8642, 8642) == (
        SSH_EXECUTABLE,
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
        "127.0.0.1:8642:127.0.0.1:8642",
        "--",
        "ghost@deck-box",
    )


def test_argv_binds_loopback_on_both_ends_and_never_gateway() -> None:
    argv = ssh_argv("ghost@deck-box", 9001, 8642)
    assert "127.0.0.1:9001:127.0.0.1:8642" in argv
    assert "-g" not in argv
    assert not any("GatewayPorts" in argument for argument in argv)
    # The destination is terminal, after the option guard.
    assert argv[-2:] == ("--", "ghost@deck-box")


def test_argv_refuses_invalid_destination_and_ports() -> None:
    with pytest.raises(ValueError, match="invalid SSH destination"):
        ssh_argv("-oProxyCommand=evil", 8642, 8642)
    with pytest.raises(ValueError, match="local port"):
        ssh_argv("ghost@deck-box", 0, 8642)
    with pytest.raises(ValueError, match="remote port"):
        ssh_argv("ghost@deck-box", 8642, 70000)


# -- fakes -----------------------------------------------------------------------------


class FakeChild:
    """A controllable ssh child; terminate/kill behaviour is scriptable."""

    def __init__(self, *, ignore_terminate: bool = False) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._ignore_terminate = ignore_terminate
        self._exited = asyncio.Event()

    def exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self._exited.set()

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignore_terminate:
            self.exit(-15)

    def kill(self) -> None:
        self.killed = True
        self.exit(-9)

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


class FakeSpawner:
    """Records every spawn argv and hands out fresh fake children."""

    def __init__(self) -> None:
        self.argvs: list[tuple[str, ...]] = []
        self.children: list[FakeChild] = []
        self.ignore_terminate = False

    async def __call__(self, argv: Sequence[str]) -> TunnelChild:
        self.argvs.append(tuple(argv))
        child = FakeChild(ignore_terminate=self.ignore_terminate)
        self.children.append(child)
        return child


class SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        await asyncio.sleep(0)


def make_tunnel(
    spawner: FakeSpawner,
    *,
    ready: Callable[[], bool] = lambda: True,
    sleep: SleepRecorder | None = None,
    states: list[TunnelState] | None = None,
    terminate_grace: float = 0.2,
) -> SshTunnel:
    async def probe() -> bool:
        return ready()

    return SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawner,
        probe=probe,
        probe_interval=0.005,
        backoff_initial=0.5,
        backoff_cap=4.0,
        terminate_grace=terminate_grace,
        sleep=sleep,
        on_state=states.append if states is not None else None,
    )


# -- supervision -----------------------------------------------------------------------


async def test_spawns_the_exact_argv_and_reports_up_on_probe_success() -> None:
    spawner = FakeSpawner()
    states: list[TunnelState] = []
    tunnel = make_tunnel(spawner, states=states)
    task = asyncio.create_task(tunnel.run())

    await wait_until(lambda: tunnel.state is TunnelState.UP)
    assert spawner.argvs == [ssh_argv("ghost@deck-box", 8642, 8642)]
    assert tunnel.last_error is None

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)
    assert states[0] is TunnelState.STARTING
    assert TunnelState.UP in states
    assert states[-1] is TunnelState.STOPPED


async def test_a_living_process_is_not_readiness() -> None:
    # The child never dies, but the local port never accepts: the tunnel
    # must stay `starting`, never optimistic `up`.
    spawner = FakeSpawner()
    tunnel = make_tunnel(spawner, ready=lambda: False)
    task = asyncio.create_task(tunnel.run())

    await wait_until(lambda: len(spawner.children) == 1)
    await asyncio.sleep(0.05)
    assert tunnel.state is TunnelState.STARTING

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def test_crash_respawns_with_bounded_exponential_backoff() -> None:
    spawner = FakeSpawner()
    sleep = SleepRecorder()
    tunnel = make_tunnel(spawner, ready=lambda: False, sleep=sleep)
    task = asyncio.create_task(tunnel.run())

    async def crash(index: int, code: int) -> None:
        await wait_until(lambda: len(spawner.children) == index + 1)
        spawner.children[index].exit(code)

    for index in range(6):
        await crash(index, 255)
    await wait_until(lambda: len(sleep.delays) >= 6)

    assert tunnel.state in (TunnelState.DOWN, TunnelState.STARTING)
    assert tunnel.last_error == "ssh exited with code 255"
    # 0.5 doubling, capped at 4.0, never reset (the forward never proved ready).
    assert sleep.delays[:6] == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0]

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def test_backoff_resets_after_the_forward_proves_ready() -> None:
    spawner = FakeSpawner()
    sleep = SleepRecorder()
    ready = False
    tunnel = make_tunnel(spawner, ready=lambda: ready, sleep=sleep)
    task = asyncio.create_task(tunnel.run())

    # Two crashes escalate the backoff.
    await wait_until(lambda: len(spawner.children) == 1)
    spawner.children[0].exit(255)
    await wait_until(lambda: len(spawner.children) == 2)
    spawner.children[1].exit(255)

    # The third child proves ready, resetting the failure budget...
    await wait_until(lambda: len(spawner.children) == 3)
    ready = True
    await wait_until(lambda: tunnel.state is TunnelState.UP)

    # ...so its own crash backs off from the start again.
    ready = False
    spawner.children[2].exit(1)
    await wait_until(lambda: len(sleep.delays) == 3)
    assert sleep.delays == [0.5, 1.0, 0.5]
    assert tunnel.last_error == "ssh exited with code 1"

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def test_spawn_failure_is_down_with_a_named_error_and_retries() -> None:
    calls = 0

    async def failing_spawn(argv: Sequence[str]) -> TunnelChild:
        nonlocal calls
        calls += 1
        raise OSError("no such file")

    async def never_ready() -> bool:
        return False

    sleep = SleepRecorder()
    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=failing_spawn,
        probe=never_ready,
        sleep=sleep,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: calls >= 3)
    assert tunnel.state in (TunnelState.DOWN, TunnelState.STARTING)
    assert tunnel.last_error == "spawn-failed (OSError)"

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def test_stop_terminates_waits_and_reaps() -> None:
    spawner = FakeSpawner()
    tunnel = make_tunnel(spawner)
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)

    child = spawner.children[0]
    assert child.terminated is True
    assert child.killed is False  # SIGTERM sufficed; no escalation
    assert child.returncode is not None  # reaped
    assert tunnel.state is TunnelState.STOPPED


async def test_stop_escalates_to_kill_when_sigterm_is_ignored() -> None:
    spawner = FakeSpawner()
    spawner.ignore_terminate = True
    tunnel = make_tunnel(spawner, terminate_grace=0.05)
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)

    child = spawner.children[0]
    assert child.terminated is True
    assert child.killed is True
    assert child.returncode is not None
    assert tunnel.state is TunnelState.STOPPED


async def test_task_cancellation_also_reaps_the_child() -> None:
    spawner = FakeSpawner()
    tunnel = make_tunnel(spawner)
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    child = spawner.children[0]
    assert child.terminated is True
    assert child.returncode is not None
    assert tunnel.state is TunnelState.STOPPED


async def test_stop_during_inflight_spawn_reaps_the_raced_child() -> None:
    # The review-reproduced race: stop() begins while _spawn_once() is
    # awaiting, so there is no child to reap yet. The spawn then completes.
    # Shutdown must be linearizable: stop() may not return until that raced
    # child is terminated and reaped, and the tunnel must never claim `up`.
    release = asyncio.Event()
    children: list[FakeChild] = []

    async def delayed_spawn(argv: Sequence[str]) -> TunnelChild:
        await release.wait()
        child = FakeChild()
        children.append(child)
        return child

    async def always_ready() -> bool:
        return True

    states: list[TunnelState] = []
    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=delayed_spawn,
        probe=always_ready,
        on_state=states.append,
    )
    task = asyncio.create_task(tunnel.run())
    await asyncio.sleep(0.05)  # the supervisor is now awaiting the spawn

    stop_task = asyncio.create_task(tunnel.stop())
    await asyncio.sleep(0.05)
    assert not stop_task.done()  # stop is linearized behind the in-flight spawn
    assert not children  # nothing spawned yet

    release.set()
    await asyncio.wait_for(stop_task, timeout=5.0)
    await asyncio.wait_for(task, timeout=5.0)

    assert len(children) == 1
    assert children[0].terminated is True
    assert children[0].returncode is not None  # reaped, not orphaned
    assert TunnelState.UP not in states  # no late `up` after stop began
    assert tunnel.state is TunnelState.STOPPED


async def test_stop_during_probe_never_publishes_up() -> None:
    # stop() lands while the child is alive and the probe is still failing;
    # the probe then succeeds — but only ever *after* the stop has been
    # requested, deterministically. The child is reaped and `up` never
    # appears: a probe success that races shutdown must lose.
    spawner = FakeSpawner()
    states: list[TunnelState] = []
    tunnel: SshTunnel | None = None

    async def ready_only_once_stopping() -> bool:
        assert tunnel is not None
        return tunnel._stop_requested.is_set()  # noqa: SLF001

    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawner,
        probe=ready_only_once_stopping,
        probe_interval=0.005,
        on_state=states.append,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: len(spawner.children) == 1)

    await asyncio.wait_for(tunnel.stop(), timeout=5.0)
    await asyncio.wait_for(task, timeout=5.0)

    assert spawner.children[0].returncode is not None
    assert TunnelState.UP not in states
    assert tunnel.state is TunnelState.STOPPED


async def test_stop_without_run_returns_immediately() -> None:
    spawner = FakeSpawner()
    tunnel = make_tunnel(spawner)
    await asyncio.wait_for(tunnel.stop(), timeout=1.0)
    assert spawner.children == []


async def test_stop_during_backoff_returns_promptly() -> None:
    spawner = FakeSpawner()

    async def never_ready() -> bool:
        return False

    # Default interruptible sleep; a crashed child pushes the tunnel into a
    # long real backoff which stop() must cut short.
    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawner,
        probe=never_ready,
        backoff_initial=60.0,
        backoff_cap=60.0,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: len(spawner.children) == 1)
    spawner.children[0].exit(255)
    await wait_until(lambda: tunnel.state is TunnelState.DOWN)

    await asyncio.wait_for(tunnel.stop(), timeout=1.0)
    await asyncio.wait_for(task, timeout=1.0)
    assert tunnel.state is TunnelState.STOPPED


async def test_state_callback_failures_never_kill_the_supervisor() -> None:
    spawner = FakeSpawner()

    def broken(state: TunnelState) -> None:
        raise RuntimeError("listener bug")

    async def probe() -> bool:
        return True

    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawner,
        probe=probe,
        on_state=broken,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)
    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)
    assert tunnel.state is TunnelState.STOPPED


# -- real processes: readiness probe and orphan-freedom --------------------------------


async def test_real_readiness_is_a_tcp_connect_to_the_local_port() -> None:
    # A real loopback listener on an ephemeral port stands in for the local
    # end of the forward; the default probe must prove it by connecting.
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    spawner = FakeSpawner()
    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=port,
        remote_port=8642,
        spawn=spawner,
        probe_interval=0.01,
    )
    task = asyncio.create_task(tunnel.run())
    try:
        await wait_until(lambda: tunnel.state is TunnelState.UP)
    finally:
        await tunnel.stop()
        await asyncio.wait_for(task, timeout=5.0)
        server.close()
        await server.wait_closed()


async def test_real_child_is_terminated_and_reaped_leaving_no_orphan() -> None:
    async def spawn_sleeper(argv: Sequence[str]) -> TunnelChild:
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
        )

    async def probe() -> bool:
        return True

    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawn_sleeper,
        probe=probe,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=5.0)
    assert tunnel.state is TunnelState.STOPPED


async def test_real_child_ignoring_sigterm_is_killed() -> None:
    children: list[TunnelChild] = []

    async def spawn(argv: Sequence[str]) -> TunnelChild:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
        )
        children.append(child)
        return child

    async def probe() -> bool:
        return True

    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=8642,
        remote_port=8642,
        spawn=spawn,
        probe=probe,
        terminate_grace=0.3,
    )
    task = asyncio.create_task(tunnel.run())
    await wait_until(lambda: tunnel.state is TunnelState.UP)
    # Give the child a moment to install its SIGTERM handler.
    await asyncio.sleep(0.3)

    await tunnel.stop()
    await asyncio.wait_for(task, timeout=10.0)
    assert children[0].returncode == -9  # escalation was required and happened
