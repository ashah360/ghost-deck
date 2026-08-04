"""Orchestrator behaviour: rendering, banks, key actions, shutdown, CLI guard."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Protocol

import aiohttp
import pytest
from aiohttp import web
from test_board import make_snapshot, make_view

from ghost_deck.cli import main
from ghost_deck.domain import DeckStatus
from ghost_deck.mac.actions import CursorNavigator
from ghost_deck.mac.app import MacDeckClient
from ghost_deck.mac.bankstate import BankStore
from ghost_deck.mac.board import (
    EMPTY_FRAME,
    FACTORY_WHITE_FRAME,
    KEYS_PER_BANK,
    LINK_DOWN_FRAME,
    LedFrame,
    render_board,
)
from ghost_deck.mac.hardware import PadEvent, PadEventKind
from ghost_deck.snapshot import Snapshot

TOKEN = "app-test-token"
BCID = "bc-00000000-0000-4000-8000-000000000001"

DIAL_CW = PadEvent(PadEventKind.DIAL_CW)
DIAL_CC = PadEvent(PadEventKind.DIAL_CC)
DIAL_PRESS = PadEvent(PadEventKind.DIAL_PRESS)


def key_down(index: int) -> PadEvent:
    return PadEvent(PadEventKind.KEY_DOWN, key_index=index)


class FakeHardware:
    """Recording hardware port; frames arrive on the event-loop thread."""

    def __init__(self) -> None:
        self.frames: list[tuple[LedFrame, ...]] = []
        self.started = False
        self.stopped = False
        self.on_event: Callable[[PadEvent], None] | None = None
        self.on_exit: Callable[[], None] | None = None

    def start(
        self,
        *,
        on_event: Callable[[PadEvent], None],
        on_link: Callable[[bool], None],
        on_exit: Callable[[], None],
    ) -> None:
        self.started = True
        self.on_event = on_event
        self.on_exit = on_exit

    def show(self, frames: tuple[LedFrame, ...]) -> None:
        self.frames.append(frames)

    def stop(self, timeout: float = 5.0) -> bool:
        self.stopped = True
        return True


class SpawnRecorder:
    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.argv_calls: list[tuple[str, ...]] = []

    async def __call__(self, *argv: str) -> int:
        self.argv_calls.append(argv)
        return self.exit_code


class AckRecorder:
    def __init__(self) -> None:
        self.uids: list[str] = []

    async def handle(self, request: web.Request) -> web.Response:
        self.uids.append(request.match_info["uid"])
        return web.json_response({"result": "acknowledged"})


class Rig:
    """A client wired to fakes plus a real loopback ack endpoint."""

    def __init__(
        self,
        base_url: str,
        session: aiohttp.ClientSession,
        acks: AckRecorder,
        tmp_path: Path,
        hardware: FakeHardware | None = None,
    ) -> None:
        self.hardware = hardware if hardware is not None else FakeHardware()
        self.spawn = SpawnRecorder()
        self.acks = acks
        self.bank_path = tmp_path / "mac-bank.json"
        self.client = MacDeckClient(
            server_url=base_url,
            token=TOKEN,
            session=session,
            hardware=self.hardware,
            bank_store=BankStore(self.bank_path),
            navigator=CursorNavigator(spawn=self.spawn),
        )

    async def settle_actions(self) -> None:
        deadline = time.monotonic() + 5.0
        while (self.client._action_tasks or self.client._acks._tasks) and (  # noqa: SLF001
            time.monotonic() < deadline
        ):
            await asyncio.sleep(0.005)

    def persisted_bank(self) -> int:
        return BankStore(self.bank_path).load()


class MakeRig(Protocol):
    def __call__(self, hardware: FakeHardware | None = None) -> Awaitable[Rig]: ...


@pytest.fixture()
async def make_rig(tmp_path: Path) -> AsyncIterator[MakeRig]:
    runners: list[web.AppRunner] = []
    sessions: list[aiohttp.ClientSession] = []

    async def _make(hardware: FakeHardware | None = None) -> Rig:
        acks = AckRecorder()
        app = web.Application()
        app.router.add_post("/v1/sessions/{uid}/ack", acks.handle)
        runner = web.AppRunner(app, shutdown_timeout=0.25)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        assert runner.addresses
        session = aiohttp.ClientSession()
        sessions.append(session)
        return Rig(f"http://127.0.0.1:{runner.addresses[0][1]}", session, acks, tmp_path, hardware)

    yield _make

    for session in sessions:
        await session.close()
    for runner in reversed(runners):
        await runner.cleanup()


ONE_BANK = make_snapshot(make_view(1, DeckStatus.RUNNING))
TWO_BANKS = make_snapshot(
    make_view(1, DeckStatus.RUNNING),
    make_view(7, DeckStatus.COMPLETED, unread=True),
)


# -- rendering ---------------------------------------------------------------------


async def test_snapshot_repaints_the_current_bank(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(ONE_BANK)
    assert rig.hardware.frames[-1] == render_board(ONE_BANK, 0, True)


# -- startup semantics: factory white until the feed resolves either way -----------


async def test_explicit_feed_down_during_bootstrap_paints_amber(make_rig: MakeRig) -> None:
    rig = await make_rig()
    # An explicit failure result resolves the bootstrap: the board must now
    # honestly claim link-down, never linger on the factory look.
    rig.client.feed_down("connect-failed (ClientConnectorError)")
    assert rig.hardware.frames[-1] == (LINK_DOWN_FRAME,) * KEYS_PER_BANK


async def test_valid_empty_snapshot_paints_dim_breathing_white(make_rig: MakeRig) -> None:
    rig = await make_rig()
    # A valid connected-but-empty snapshot is healthy: very dim breathing
    # white, clearly distinct from the factory-white bootstrap look.
    rig.client.feed_snapshot(make_snapshot())
    assert rig.hardware.frames[-1] == (EMPTY_FRAME,) * KEYS_PER_BANK


async def test_feed_down_renders_the_amber_overlay(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(ONE_BANK)
    rig.client.feed_down("stale")
    assert rig.hardware.frames[-1] == (LINK_DOWN_FRAME,) * KEYS_PER_BANK
    # Recovery renders the authoritative board again.
    rig.client.feed_snapshot(ONE_BANK)
    assert rig.hardware.frames[-1] == render_board(ONE_BANK, 0, True)


# -- banks -------------------------------------------------------------------------


async def test_dial_steps_banks_with_wraparound_and_persists(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(TWO_BANKS)

    rig.client._handle_pad_event(DIAL_CW)  # noqa: SLF001
    assert rig.hardware.frames[-1] == render_board(TWO_BANKS, 1, True)
    assert rig.persisted_bank() == 1

    rig.client._handle_pad_event(DIAL_CW)  # noqa: SLF001 - wraps to bank 0
    assert rig.hardware.frames[-1] == render_board(TWO_BANKS, 0, True)
    assert rig.persisted_bank() == 0

    rig.client._handle_pad_event(DIAL_CC)  # noqa: SLF001 - wraps backwards
    assert rig.hardware.frames[-1] == render_board(TWO_BANKS, 1, True)

    rig.client._handle_pad_event(DIAL_PRESS)  # noqa: SLF001 - home to bank 0
    assert rig.hardware.frames[-1] == render_board(TWO_BANKS, 0, True)
    assert rig.persisted_bank() == 0


async def test_dial_on_a_single_bank_changes_nothing(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(ONE_BANK)
    painted = len(rig.hardware.frames)

    rig.client._handle_pad_event(DIAL_CW)  # noqa: SLF001
    rig.client._handle_pad_event(DIAL_CC)  # noqa: SLF001
    rig.client._handle_pad_event(DIAL_PRESS)  # noqa: SLF001

    assert len(rig.hardware.frames) == painted  # no repaint, no bank churn
    assert rig.persisted_bank() == 0


async def test_persisted_bank_is_restored_and_clamped(make_rig: MakeRig, tmp_path: Path) -> None:
    BankStore(tmp_path / "mac-bank.json").save(1)
    rig = await make_rig()
    rig.client.feed_snapshot(TWO_BANKS)
    assert rig.hardware.frames[-1] == render_board(TWO_BANKS, 1, True)

    # Banks shrink: the persisted bank no longer exists and is clamped.
    rig.client.feed_snapshot(ONE_BANK)
    assert rig.hardware.frames[-1] == render_board(ONE_BANK, 0, True)
    assert rig.persisted_bank() == 0


async def test_empty_dashboard_still_has_one_bank(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(make_snapshot())
    rig.client._handle_pad_event(DIAL_CW)  # noqa: SLF001
    assert rig.hardware.frames[-1] == (EMPTY_FRAME,) * KEYS_PER_BANK
    assert rig.persisted_bank() == 0


# -- key actions -------------------------------------------------------------------


async def test_running_slot_press_navigates_without_ack(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(ONE_BANK)
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert rig.spawn.argv_calls == [
        ("open", "cursor://anysphere.cursor-deeplink/background-agent?bcId=" + BCID)
    ]
    assert rig.acks.uids == []


async def test_terminal_unread_press_navigates_then_acks_once(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(TWO_BANKS)
    rig.client._handle_pad_event(DIAL_CW)  # noqa: SLF001 - bank 1 holds slot 7
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert len(rig.spawn.argv_calls) == 1
    assert rig.acks.uids == ["uid-7"]


async def test_acknowledged_terminal_press_navigates_without_ack(make_rig: MakeRig) -> None:
    rig = await make_rig()
    snapshot = make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=False))
    rig.client.feed_snapshot(snapshot)
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert len(rig.spawn.argv_calls) == 1
    assert rig.acks.uids == []


async def test_empty_key_press_is_a_no_op(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(ONE_BANK)
    painted = len(rig.hardware.frames)
    rig.client._handle_pad_event(key_down(3))  # noqa: SLF001 - slot 4 is empty
    await rig.settle_actions()

    assert rig.spawn.argv_calls == []
    assert rig.acks.uids == []
    assert len(rig.hardware.frames) == painted  # the frame was never corrupted


async def test_slot_without_navigable_bcid_is_a_visible_no_op(
    make_rig: MakeRig, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await make_rig()
    view = make_view(1, DeckStatus.RUNNING).model_copy(update={"cursor_session_id": None})
    rig.client.feed_snapshot(make_snapshot(view))
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert rig.spawn.argv_calls == []
    assert "no navigable Cursor session id" in caplog.text


async def test_key_press_while_feed_is_down_does_nothing(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.client.feed_snapshot(TWO_BANKS)
    rig.client.feed_down("stale")
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert rig.spawn.argv_calls == []
    assert rig.acks.uids == []


async def test_failed_navigation_never_acks(make_rig: MakeRig) -> None:
    rig = await make_rig()
    rig.spawn.exit_code = 1  # `open` fails
    snapshot = make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=True))
    rig.client.feed_snapshot(snapshot)
    rig.client._handle_pad_event(key_down(0))  # noqa: SLF001
    await rig.settle_actions()

    assert len(rig.spawn.argv_calls) == 1
    assert rig.acks.uids == []  # the slot stays unread for another press


# -- lifecycle ---------------------------------------------------------------------


async def test_run_paints_factory_white_first_then_shuts_down_cleanly(make_rig: MakeRig) -> None:
    rig = await make_rig()
    task = asyncio.get_running_loop().create_task(rig.client.run())
    try:
        deadline = time.monotonic() + 5.0
        while not rig.hardware.started and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert rig.hardware.started
        # Until the feed produces a snapshot or an explicit failure, the
        # board stays factory-like solid white — never a claimed link-down.
        assert rig.hardware.frames[0] == (FACTORY_WHITE_FRAME,) * KEYS_PER_BANK
    finally:
        rig.client.request_stop()
        exit_code = await asyncio.wait_for(task, timeout=10.0)

    assert exit_code == 0
    assert rig.hardware.stopped is True


async def test_pad_events_cross_threads_through_the_bounded_handoff(
    make_rig: MakeRig,
) -> None:
    rig = await make_rig()
    task = asyncio.get_running_loop().create_task(rig.client.run())
    try:
        deadline = time.monotonic() + 5.0
        while rig.hardware.on_event is None and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        rig.client.feed_snapshot(TWO_BANKS)

        on_event = rig.hardware.on_event
        assert on_event is not None
        thread = threading.Thread(target=on_event, args=(DIAL_CW,))
        thread.start()
        thread.join()

        expected = render_board(TWO_BANKS, 1, True)
        while expected not in rig.hardware.frames and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert expected in rig.hardware.frames
        assert rig.persisted_bank() == 1
    finally:
        rig.client.request_stop()
        await asyncio.wait_for(task, timeout=10.0)


class StopEmittingHardware(FakeHardware):
    """Emits one last pad event while ``stop()`` is running.

    Models the reproduced blocker: the real hardware thread can deliver an
    event between shutdown starting and the thread being joined. That event
    must never start a navigation or an acknowledgement.
    """

    def __init__(self, event: PadEvent) -> None:
        super().__init__()
        self._event = event

    def stop(self, timeout: float = 5.0) -> bool:
        assert self.on_event is not None
        self.on_event(self._event)  # arrives mid-shutdown, from the pad thread
        return super().stop(timeout)


async def run_to_stop_with_snapshot(rig: Rig, snapshot: Snapshot) -> int:
    """Run the client, deliver one snapshot, then stop and return exit code."""
    task = asyncio.get_running_loop().create_task(rig.client.run())
    deadline = time.monotonic() + 5.0
    while not rig.hardware.started and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    assert rig.hardware.started
    rig.client.feed_snapshot(snapshot)
    rig.client.request_stop()
    return await asyncio.wait_for(task, timeout=10.0)


async def test_key_event_during_stop_never_navigates(make_rig: MakeRig) -> None:
    rig = await make_rig(hardware=StopEmittingHardware(key_down(0)))
    exit_code = await run_to_stop_with_snapshot(rig, ONE_BANK)  # slot 1 running

    assert exit_code == 0
    assert rig.spawn.argv_calls == []  # no subprocess after shutdown began
    assert rig.acks.uids == []
    assert not rig.client._action_tasks  # noqa: SLF001 - nothing left pending
    assert not rig.client._acks._tasks  # noqa: SLF001


async def test_terminal_unread_key_during_stop_never_acks(make_rig: MakeRig) -> None:
    rig = await make_rig(hardware=StopEmittingHardware(key_down(0)))
    unread = make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=True))
    exit_code = await run_to_stop_with_snapshot(rig, unread)

    assert exit_code == 0
    assert rig.spawn.argv_calls == []
    assert rig.acks.uids == []  # no HTTP ack was ever sent
    assert not rig.client._action_tasks  # noqa: SLF001
    assert not rig.client._acks._tasks  # noqa: SLF001


class StuckHardware(FakeHardware):
    """A hardware thread that fails to join within its stop timeout."""

    def stop(self, timeout: float = 5.0) -> bool:
        self.stopped = True
        return False


async def test_hardware_stop_failure_returns_nonzero(make_rig: MakeRig) -> None:
    rig = await make_rig(hardware=StuckHardware())
    exit_code = await run_to_stop_with_snapshot(rig, ONE_BANK)

    assert exit_code == 1  # a thread that failed to stop is never a clean exit


async def test_unexpected_hardware_exit_stops_the_client_visibly(
    make_rig: MakeRig,
) -> None:
    rig = await make_rig()
    task = asyncio.get_running_loop().create_task(rig.client.run())
    deadline = time.monotonic() + 5.0
    while rig.hardware.on_exit is None and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    on_exit = rig.hardware.on_exit
    assert on_exit is not None
    on_exit()  # the hardware thread died on its own

    exit_code = await asyncio.wait_for(task, timeout=10.0)
    assert exit_code == 1


# -- CLI platform guard ---------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "darwin", reason="guard only fires off-macOS")
def test_mac_command_refuses_non_macos_before_anything_else(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # No token file, no server, no hardware: the platform guard must win
    # before any of those are even looked at.
    exit_code = main(["mac"])
    err = capsys.readouterr().err
    assert exit_code == 2
    assert "macOS" in err
    assert "run it on the Mac" in err


@pytest.mark.skipif(sys.platform == "darwin", reason="guard only fires off-macOS")
def test_mac_command_accepts_its_flags_but_still_guards(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    exit_code = main(
        [
            "mac",
            "--server-url",
            "http://127.0.0.1:9999",
            "--token-file",
            str(tmp_path / "token"),
            "--stale-after",
            "30",
        ]
    )
    assert exit_code == 2
    assert "macOS" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    [
        # Remote hosts: the bearer token must never cross the network in
        # cleartext. This client talks to the local end of an SSH forward.
        "http://evil.example:8642",
        "http://192.168.1.10:8642",
        "http://10.0.0.5:8642",
        "http://[2001:db8::1]:8642",
        "http://127.0.0.2:8642",  # only the exact loopback forms are allowed
        # No TLS abstractions in this slice: plain loopback HTTP only.
        "https://127.0.0.1:8642",
        "ftp://127.0.0.1:8642",
        "http://",
        "127.0.0.1:8642",  # missing scheme
        # Credentials, query, fragment, and paths never belong in the URL.
        "http://user:secret@127.0.0.1:8642",
        "http://127.0.0.1:8642?token=x",
        "http://127.0.0.1:8642#frag",
        "http://127.0.0.1:8642/v1",
        "http://127.0.0.1:8642//",
        # Ports: out of range, non-numeric, and 0 are not destinations.
        "http://127.0.0.1:99999",
        "http://127.0.0.1:-1",
        "http://127.0.0.1:port",
        "http://127.0.0.1:0",
    ],
)
def test_mac_command_rejects_non_loopback_or_malformed_server_urls(url: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["mac", "--server-url", url])
    assert excinfo.value.code == 2


@pytest.mark.skipif(sys.platform == "darwin", reason="guard only fires off-macOS")
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8642",
        "http://127.0.0.1:8642/",  # root path tolerated and normalized
        "http://localhost:8642",
        "http://LOCALHOST:8642",  # hostname comparison is case-insensitive
        "http://[::1]:8642",
        "http://127.0.0.1",  # default port 80 is a valid local forward
    ],
)
def test_mac_command_accepts_loopback_server_urls(
    url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # The URL passes argparse; on Linux the run is then refused by the
    # platform guard — which proves parsing succeeded.
    exit_code = main(["mac", "--server-url", url])
    assert exit_code == 2
    assert "macOS" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["0", "-5", "abc"])
def test_mac_command_rejects_non_positive_stale_after(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["mac", "--stale-after", value])
    assert excinfo.value.code == 2


# -- CLI tunnel/health flags (validated before the platform guard) ---------------------


@pytest.mark.parametrize(
    "destination",
    ["-oProxyCommand=evil", "ssh://ghost@host", "ghost@host:22", "ghost @host"],
)
def test_mac_command_rejects_malformed_ssh_destinations(destination: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["mac", "--ssh-destination", destination])
    assert excinfo.value.code == 2


@pytest.mark.parametrize("value", ["0", "65536", "-1", "abc"])
def test_mac_command_rejects_unforwardable_ports(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["mac", "--ssh-destination", "ghost@deck-box", "--ssh-local-port", value])
    assert excinfo.value.code == 2


@pytest.mark.parametrize("flag", ["--ssh-local-port", "--ssh-remote-port"])
def test_mac_command_forward_ports_require_a_destination(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(["mac", flag, "8642"])
    assert exit_code == 2
    assert "require --ssh-destination" in capsys.readouterr().err


def test_mac_command_rejects_local_port_that_disagrees_with_server_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["mac", "--ssh-destination", "ghost@deck-box", "--ssh-local-port", "9000"])
    assert exit_code == 2
    assert "does not match the --server-url port" in capsys.readouterr().err


def test_mac_command_refuses_health_file_under_hermes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    exit_code = main(["mac", "--health-file", str(tmp_path / ".hermes" / "health.json")])
    assert exit_code == 2
    assert "refusing to write the health file under ~/.hermes" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "darwin", reason="guard only fires off-macOS")
def test_mac_command_accepts_consistent_tunnel_flags_then_platform_guards(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Consistent tunnel flags pass validation; on Linux the run is then
    # refused by the platform guard — proving parsing succeeded and that no
    # tunnel or hardware side effect precedes the guard.
    exit_code = main(
        [
            "mac",
            "--server-url",
            "http://127.0.0.1:9001",
            "--ssh-destination",
            "ghost@deck-box",
            "--ssh-local-port",
            "9001",
            "--ssh-remote-port",
            "8642",
        ]
    )
    assert exit_code == 2
    assert "macOS" in capsys.readouterr().err
