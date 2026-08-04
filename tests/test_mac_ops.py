"""Non-hardware operations harness: tunnel + feed + health + watchdog together.

A real in-process Ghost Deck server feeds the real SSE client, but only
through a test-owned TCP relay standing in for sshd's ``-L`` forward. The
tunnel supervisor spawns real (sleeper) child processes through its fake
spawner, probes the relay's port for readiness, and publishes state into a
real health file on disk, which the watchdog's pure menu model judges.

The proven progression, end to end without hardware:

1. no forward → the board breathes amber and the watchdog shows ``GD !``;
2. forward up + snapshot + pad link → ``GD ✓`` over a live health file;
3. the controller's heartbeat stops advancing → ``GD ×``;
4. forward and child die → amber and ``GD !`` again, with a respawn;
5. shutdown reaps every child and leaves a terminal ``stopped`` document.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path

import aiohttp
import pytest
from conftest import source_entry, write_registry
from test_board import make_snapshot, make_view
from test_mac_app import FakeHardware

from ghost_deck.domain import DeckStatus
from ghost_deck.mac.app import MacDeckClient
from ghost_deck.mac.bankstate import BankStore
from ghost_deck.mac.board import KEYS_PER_BANK, LINK_DOWN_FRAME, LedFrame, render_board
from ghost_deck.mac.feed import make_client_session
from ghost_deck.mac.health import (
    ClientState,
    HealthPublisher,
    HealthWriter,
    LinkState,
    MacHealth,
    TunnelHealth,
)
from ghost_deck.mac.menubar import (
    STALE_AFTER,
    TITLE_DEAD,
    TITLE_DEGRADED,
    TITLE_HEALTHY,
    MenuModel,
    menu_model,
    parse_health,
    read_health_document,
)
from ghost_deck.mac.tunnel import SshTunnel, TunnelChild, TunnelState, ssh_argv
from ghost_deck.server import DeckServer, start_server
from ghost_deck.store import DeckStore

TOKEN = "ops-test-token"


async def wait_until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeForward:
    """A test-owned TCP relay standing in for sshd's local forward."""

    def __init__(self, local_port: int, target_port: int) -> None:
        self._local_port = local_port
        self._target_port = target_port
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        assert self._server is None
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self._local_port)

    async def stop(self) -> None:
        # Tear down the relayed connections *before* wait_closed(): since
        # Python 3.13 Server.wait_closed() waits for every connection to
        # detach, so awaiting it while a long-lived SSE relay is still open
        # deadlocks. The timeout is a hard bound so a broken relay can fail
        # a test but never hang the suite.
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for writer in self._writers:
            writer.close()
        self._writers.clear()
        if self._server is not None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(5.0):
                    await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                "127.0.0.1", self._target_port
            )
        except OSError:
            writer.close()
            return
        self._writers.extend((writer, upstream_writer))
        for source, sink in ((reader, upstream_writer), (upstream_reader, writer)):
            task = asyncio.create_task(self._pump(source, sink))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()


class SleeperSpawner:
    """The fake ssh: records argv, spawns real (harmless) child processes.

    The child is deterministic and test-owned: it stays alive until the
    supervisor terminates or kills it, and never expires on its own clock —
    a naturally exiting child would put the supervisor into an endless
    crash/respawn loop that no test phase could wait out.
    """

    def __init__(self) -> None:
        self.argvs: list[tuple[str, ...]] = []
        self.children: list[asyncio.subprocess.Process] = []

    async def __call__(self, argv: Sequence[str]) -> TunnelChild:
        self.argvs.append(tuple(argv))
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time\nwhile True: time.sleep(3600)",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
        )
        self.children.append(child)
        return child


class LinkedHardware(FakeHardware):
    """FakeHardware that also exposes the pad-link callback to the test."""

    def __init__(self) -> None:
        super().__init__()
        self.on_link_callback: Callable[[bool], None] | None = None

    def start(
        self,
        *,
        on_event: Callable[..., None],
        on_link: Callable[[bool], None],
        on_exit: Callable[[], None],
    ) -> None:
        super().start(on_event=on_event, on_link=on_link, on_exit=on_exit)
        self.on_link_callback = on_link


class OpsHarness:
    def __init__(
        self,
        server: DeckServer,
        registry: Path,
        client: MacDeckClient,
        hardware: LinkedHardware,
        spawner: SleeperSpawner,
        tunnel: SshTunnel,
        forward: FakeForward,
        health_path: Path,
        local_port: int,
    ) -> None:
        self.server = server
        self.registry = registry
        self.client = client
        self.hardware = hardware
        self.spawner = spawner
        self.tunnel = tunnel
        self.forward = forward
        self.health_path = health_path
        self.local_port = local_port
        self.task: asyncio.Task[int] | None = None

    def set_registry(self, entries: dict[str, dict[str, object]]) -> None:
        write_registry(self.registry, entries)
        self.server.service.poll_registry_once()

    def health(self) -> MacHealth | None:
        return parse_health(read_health_document(self.health_path))

    def menu(self, now: float | None = None) -> MenuModel:
        return menu_model(self.health(), now if now is not None else time.time())

    def pad_link(self, up: bool) -> None:
        assert self.hardware.on_link_callback is not None
        self.hardware.on_link_callback(up)

    async def wait_frames(
        self, predicate: Callable[[tuple[LedFrame, ...]], bool], timeout: float = 10.0
    ) -> None:
        deadline = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < deadline:
            frames = self.hardware.frames
            for index in range(seen, len(frames)):
                if predicate(frames[index]):
                    return
            seen = len(frames)
            await asyncio.sleep(0.01)
        raise AssertionError("expected frame never rendered")


@pytest.fixture()
async def ops(tmp_path: Path) -> AsyncIterator[OpsHarness]:
    registry = tmp_path / "registry.json"
    write_registry(registry, {})
    store = DeckStore.open(tmp_path / "state" / "deck.sqlite3")
    server = await start_server(
        store=store,
        registry_path=registry,
        token=TOKEN,
        port=0,
        poll_interval=3600.0,  # reconciliation is driven explicitly
        sweep_interval=3600.0,
        heartbeat=0.5,
    )
    local_port = free_port()
    forward = FakeForward(local_port, server.port)
    spawner = SleeperSpawner()
    health_path = tmp_path / "health.json"
    publisher = HealthPublisher(HealthWriter(health_path), tunnel=TunnelHealth.STARTING)

    def on_tunnel_state(state: TunnelState) -> None:
        publisher.set_tunnel(state, error=tunnel.last_error)

    tunnel = SshTunnel(
        destination="ghost@deck-box",
        local_port=local_port,
        remote_port=8642,
        spawn=spawner,
        probe_interval=0.05,
        backoff_initial=0.05,
        backoff_cap=0.2,
        terminate_grace=2.0,
        on_state=on_tunnel_state,
    )
    session = make_client_session()
    hardware = LinkedHardware()
    client = MacDeckClient(
        server_url=f"http://127.0.0.1:{local_port}",
        token=TOKEN,
        session=session,
        hardware=hardware,
        bank_store=BankStore(tmp_path / "mac-bank.json"),
        stale_after=30.0,
        health=publisher,
        tunnel=tunnel,
    )
    harness = OpsHarness(
        server, registry, client, hardware, spawner, tunnel, forward, health_path, local_port
    )
    harness.task = asyncio.get_running_loop().create_task(client.run())
    try:
        yield harness
        if not harness.task.done():
            client.request_stop()
            try:
                await asyncio.wait_for(harness.task, timeout=10.0)
            except TimeoutError:
                harness.task.cancel()
                await asyncio.gather(harness.task, return_exceptions=True)
    finally:
        # Unconditional reaping: no child, relay, server, or session may
        # outlive the test even when an assertion or timeout already failed
        # it, and every step is hard-bounded so teardown itself cannot hang.
        if not harness.task.done():
            harness.task.cancel()
            await asyncio.gather(harness.task, return_exceptions=True)
        for child in spawner.children:
            if child.returncode is None:
                child.kill()
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(5.0):
                        await child.wait()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5.0):
                await forward.stop()
        await session.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5.0):
                await server.stop()
        store.close()


async def test_operations_progression_from_down_to_healthy_to_dead(ops: OpsHarness) -> None:
    # -- 1. Tunnel down: the child runs but nothing listens on the local
    # port, so the tunnel never claims up, the feed cannot connect, the
    # board breathes amber, and the watchdog is degraded — not dead.
    await ops.wait_frames(lambda frames: frames == (LINK_DOWN_FRAME,) * KEYS_PER_BANK)
    await wait_until(lambda: len(ops.spawner.argvs) >= 1)
    assert ops.spawner.argvs[0] == ssh_argv("ghost@deck-box", ops.local_port, 8642)

    def controller_reports_feed_down() -> bool:
        document = ops.health()
        return (
            document is not None
            and document.client is ClientState.RUNNING
            and document.feed is LinkState.DOWN
        )

    await wait_until(controller_reports_feed_down)
    degraded = ops.menu()
    assert degraded.title == TITLE_DEGRADED
    assert degraded.rows[3] in ("tunnel: starting", "tunnel: down")

    # -- 2. The pad link and the forward come up and a session is dispatched:
    # real bytes flow registry → server → relay → SSE → renderer, the health
    # file reports everything up, and the watchdog turns healthy.
    ops.pad_link(True)
    await ops.forward.start()
    ops.set_registry({"alpha": source_entry(status="running")})
    running_board = render_board(make_snapshot(make_view(1, DeckStatus.RUNNING)), 0, True)
    await ops.wait_frames(lambda frames: frames == running_board)

    def controller_reports_all_up() -> bool:
        document = ops.health()
        return (
            document is not None
            and document.client is ClientState.RUNNING
            and document.feed is LinkState.UP
            and document.pad is LinkState.UP
            and document.tunnel is TunnelHealth.UP
            and document.revision is not None
        )

    await wait_until(controller_reports_all_up)
    healthy = ops.menu()
    assert healthy.title == TITLE_HEALTHY
    assert healthy.rows[0].startswith("controller: running")
    assert "tunnel: up" in healthy.rows

    # The heartbeat keeps advancing while nothing else changes.
    document = ops.health()
    assert document is not None
    await wait_until(
        lambda: (latest := ops.health()) is not None and latest.updated_at > document.updated_at
    )

    # -- 3. If the controller's heartbeat stopped advancing, the same file
    # judged a stale-threshold later is dead — the watchdog never trusts a
    # frozen document.
    frozen = ops.health()
    assert frozen is not None
    stale = menu_model(frozen, frozen.updated_at + STALE_AFTER + 1.0)
    assert stale.title == TITLE_DEAD
    assert stale.rows[0].startswith("controller: stale")

    # -- 4. The forward and the ssh child die together (as with a real
    # network cut): amber board, degraded watchdog, and a supervised respawn.
    await ops.forward.stop()
    ops.spawner.children[0].terminate()
    await ops.wait_frames(lambda frames: frames == (LINK_DOWN_FRAME,) * KEYS_PER_BANK)
    await wait_until(controller_reports_feed_down)
    assert ops.menu().title == TITLE_DEGRADED
    await wait_until(lambda: len(ops.spawner.children) >= 2)  # respawned

    # -- 5. Shutdown: the run ends cleanly, every spawned child is reaped
    # (no orphan tunnel), and the terminal document is `stopped` — which the
    # watchdog immediately shows as dead.
    ops.client.request_stop()
    assert ops.task is not None
    exit_code = await asyncio.wait_for(ops.task, timeout=10.0)
    assert exit_code == 0
    for child in ops.spawner.children:
        assert child.returncode is not None
    final = ops.health()
    assert final is not None
    assert final.client is ClientState.STOPPED
    assert ops.menu().title == TITLE_DEAD


# -- lifecycle failure matrix ------------------------------------------------------------
#
# Any startup, runtime, or cleanup failure must return nonzero, record one
# safe named error, and still run every remaining cleanup stage: no tunnel
# child or task may survive, and the final health document says `failed`.


class RepaintExplodingHardware(LinkedHardware):
    def show(self, frames: tuple[LedFrame, ...]) -> None:
        raise RuntimeError("repaint boom")


class StartExplodingHardware(LinkedHardware):
    def start(self, **kwargs: object) -> None:
        raise RuntimeError("hardware start boom")


class StopRaisingHardware(LinkedHardware):
    def stop(self, timeout: float = 5.0) -> bool:
        raise RuntimeError("hardware stop boom")


class RunExplodingTunnel(SshTunnel):
    async def run(self) -> None:
        raise RuntimeError("tunnel run boom")


class StopExplodingTunnel(SshTunnel):
    async def stop(self) -> None:
        raise RuntimeError("tunnel stop boom")


@pytest.mark.parametrize(
    ("hardware_cls", "tunnel_cls", "break_acks", "expects_child", "expected_error"),
    [
        pytest.param(
            RepaintExplodingHardware,
            SshTunnel,
            False,
            False,
            "client-failed (RuntimeError)",
            id="repaint",
        ),
        pytest.param(
            StartExplodingHardware,
            SshTunnel,
            False,
            False,
            "client-failed (RuntimeError)",
            id="hardware-start",
        ),
        pytest.param(
            LinkedHardware,
            RunExplodingTunnel,
            False,
            False,
            "tunnel-supervisor-ended",
            id="tunnel-run",
        ),
        pytest.param(
            LinkedHardware,
            StopExplodingTunnel,
            False,
            True,
            "shutdown-tunnel-stop-failed",
            id="tunnel-stop",
        ),
        pytest.param(
            StopRaisingHardware,
            SshTunnel,
            False,
            True,
            "shutdown-hardware-stop-failed",
            id="hardware-stop",
        ),
        pytest.param(
            LinkedHardware,
            SshTunnel,
            True,
            True,
            "shutdown-ack-close-failed",
            id="ack-close",
        ),
    ],
)
async def test_lifecycle_failure_matrix(
    hardware_cls: type[LinkedHardware],
    tunnel_cls: type[SshTunnel],
    break_acks: bool,
    expects_child: bool,
    expected_error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ghost_deck.mac.app._TUNNEL_JOIN_GRACE", 0.3)
    health_path = tmp_path / "health.json"
    publisher = HealthPublisher(HealthWriter(health_path), tunnel=TunnelHealth.STARTING)
    spawner = SleeperSpawner()
    tunnel: SshTunnel | None = None

    def on_tunnel_state(state: TunnelState) -> None:
        assert tunnel is not None
        publisher.set_tunnel(state, error=tunnel.last_error)

    tunnel = tunnel_cls(
        destination="ghost@deck-box",
        local_port=free_port(),  # nothing listens: the probe never succeeds
        remote_port=8642,
        spawn=spawner,
        probe_interval=0.02,
        backoff_initial=0.05,
        backoff_cap=0.2,
        terminate_grace=2.0,
        on_state=on_tunnel_state,
    )
    hardware = hardware_cls()
    session = aiohttp.ClientSession()
    client = MacDeckClient(
        server_url=f"http://127.0.0.1:{free_port()}",
        token=TOKEN,
        session=session,
        hardware=hardware,
        bank_store=BankStore(tmp_path / "mac-bank.json"),
        health=publisher,
        tunnel=tunnel,
    )
    if break_acks:

        async def broken_aclose() -> None:
            raise RuntimeError("ack close boom")

        monkeypatch.setattr(client._acks, "aclose", broken_aclose)  # noqa: SLF001

    task = asyncio.get_running_loop().create_task(client.run())
    try:
        if expects_child:
            await wait_until(lambda: len(spawner.children) >= 1, timeout=5.0)
        await wait_until(lambda: task.done() or hardware.started, timeout=5.0)
        if not task.done():
            client.request_stop()
        exit_code = await asyncio.wait_for(task, timeout=10.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for child in spawner.children:
            if child.returncode is None:
                child.kill()
                await child.wait()
        await session.close()

    assert exit_code == 1
    # One safe named error, and the terminal document says failed.
    document = parse_health(read_health_document(health_path))
    assert document is not None
    assert document.client is ClientState.FAILED
    assert document.last_error == expected_error
    # No child survived any of it, and no client task lingers.
    for child in spawner.children:
        assert child.returncode is not None
    assert not client._action_tasks  # noqa: SLF001
    if expects_child:
        assert tunnel.state is TunnelState.STOPPED


class ExplodingSink:
    """A health sink that raises: worse than any real writer ever behaves."""

    def write(self, health: MacHealth) -> bool:
        raise RuntimeError("sink boom")


async def test_broken_health_sink_fails_visibly_and_cleanly(tmp_path: Path) -> None:
    # The real writer absorbs OSError and never raises; a raising sink is a
    # programming error. It must surface as a nonzero exit, not a crash,
    # a leaked task, or a started hardware thread.
    publisher = HealthPublisher(ExplodingSink())
    hardware = LinkedHardware()
    session = aiohttp.ClientSession()
    client = MacDeckClient(
        server_url=f"http://127.0.0.1:{free_port()}",
        token=TOKEN,
        session=session,
        hardware=hardware,
        bank_store=BankStore(tmp_path / "mac-bank.json"),
        health=publisher,
    )
    try:
        exit_code = await asyncio.wait_for(client.run(), timeout=10.0)
    finally:
        await session.close()

    assert exit_code == 1
    assert hardware.started is False  # the failure preceded any hardware start
    assert not client._action_tasks  # noqa: SLF001


async def test_hardware_death_publishes_failed_with_a_named_error(tmp_path: Path) -> None:
    """The classic freeze: the pad thread dies → health says failed, GD ×."""
    health_path = tmp_path / "health.json"
    publisher = HealthPublisher(HealthWriter(health_path))
    hardware = LinkedHardware()
    session = aiohttp.ClientSession()
    client = MacDeckClient(
        server_url=f"http://127.0.0.1:{free_port()}",  # nothing listens; irrelevant here
        token=TOKEN,
        session=session,
        hardware=hardware,
        bank_store=BankStore(tmp_path / "mac-bank.json"),
        health=publisher,
    )
    task = asyncio.get_running_loop().create_task(client.run())
    try:
        await wait_until(lambda: hardware.on_exit is not None, timeout=5.0)
        assert hardware.on_exit is not None
        hardware.on_exit()  # the hardware thread died on its own
        exit_code = await asyncio.wait_for(task, timeout=10.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await session.close()

    assert exit_code == 1
    document = parse_health(read_health_document(health_path))
    assert document is not None
    assert document.client is ClientState.FAILED
    assert document.last_error == "hardware-thread-exited"
    assert document.tunnel is TunnelHealth.DISABLED  # no destination was supplied
    assert menu_model(document, document.updated_at).title == TITLE_DEAD
