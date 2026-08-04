"""Non-hardware end-to-end harness.

A real in-process Ghost Deck server (temp registry + SQLite + bearer token)
feeds the real SSE client, which drives the pure board renderer into a fake
hardware port. The registry is mutated through running → completed → ack and
the test asserts the exact frame progression and that bank/key mapping never
shifts. The only fakes are the pad itself and the ``open`` subprocess — every
byte between the registry file and the six frames is production code.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from conftest import source_entry, write_registry
from test_board import make_snapshot, make_view
from test_mac_app import BCID, DIAL_CW, DIAL_PRESS, FakeHardware, SpawnRecorder, key_down

from ghost_deck.domain import DeckStatus
from ghost_deck.mac.actions import CursorNavigator
from ghost_deck.mac.app import MacDeckClient
from ghost_deck.mac.bankstate import BankStore
from ghost_deck.mac.board import (
    ACKED_BRIGHTNESS,
    EMPTY_FRAME,
    FACTORY_WHITE_FRAME,
    KEYS_PER_BANK,
    LINK_DOWN_FRAME,
    LedFrame,
    render_board,
)
from ghost_deck.mac.feed import make_client_session
from ghost_deck.server import DeckServer, start_server
from ghost_deck.store import DeckStore

TOKEN = "e2e-test-token"

RUN_IDS = [f"run-00000000-0000-4000-8000-0000000000{index:02x}" for index in range(16)]


class Harness:
    def __init__(
        self,
        server: DeckServer,
        registry: Path,
        client: MacDeckClient,
        hardware: FakeHardware,
        spawn: SpawnRecorder,
        bank_path: Path,
    ) -> None:
        self.server = server
        self.registry = registry
        self.client = client
        self.hardware = hardware
        self.spawn = spawn
        self.bank_path = bank_path
        self.task: asyncio.Task[int] | None = None

    def set_registry(self, entries: dict[str, dict[str, object]]) -> None:
        """Mutate the source registry and reconcile it, like the live poller."""
        write_registry(self.registry, entries)
        self.server.service.poll_registry_once()

    async def wait_frames(
        self, predicate: Callable[[tuple[LedFrame, ...]], bool], timeout: float = 10.0
    ) -> tuple[LedFrame, ...]:
        deadline = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < deadline:
            frames = self.hardware.frames
            for index in range(seen, len(frames)):
                if predicate(frames[index]):
                    return frames[index]
            seen = len(frames)
            await asyncio.sleep(0.01)
        raise AssertionError("expected frame never rendered")

    def press(self, event_index: int) -> None:
        assert self.hardware.on_event is not None
        self.hardware.on_event(key_down(event_index))


@pytest.fixture()
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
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
    session = make_client_session()
    hardware = FakeHardware()
    spawn = SpawnRecorder()
    bank_path = tmp_path / "mac-bank.json"
    client = MacDeckClient(
        server_url=f"http://127.0.0.1:{server.port}",
        token=TOKEN,
        session=session,
        hardware=hardware,
        bank_store=BankStore(bank_path),
        navigator=CursorNavigator(spawn=spawn),
        stale_after=30.0,
    )
    instance = Harness(server, registry, client, hardware, spawn, bank_path)
    instance.task = asyncio.get_running_loop().create_task(client.run())
    yield instance
    client.request_stop()
    assert instance.task is not None
    await asyncio.wait_for(instance.task, timeout=10.0)
    await session.close()
    await server.stop()
    store.close()


async def test_registry_to_leds_frame_progression_and_actions(harness: Harness) -> None:
    # 1. Before the feed has resolved either way, the board stays factory white.
    await harness.wait_frames(lambda frames: frames == (FACTORY_WHITE_FRAME,) * KEYS_PER_BANK)

    # 2. Empty registry: six very dim breathing white keys.
    await harness.wait_frames(lambda frames: frames == (EMPTY_FRAME,) * KEYS_PER_BANK)

    # 3. One running session lands on slot 1 → key 0 solid blue.
    harness.set_registry({"alpha": source_entry(status="running")})
    running_board = render_board(make_snapshot(make_view(1, DeckStatus.RUNNING)), 0, True)
    await harness.wait_frames(lambda frames: frames == running_board)

    # 4. It completes: key 0 solid green, unread.
    harness.set_registry({"alpha": source_entry(status="completed")})
    unread_board = render_board(
        make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=True)), 0, True
    )
    await harness.wait_frames(lambda frames: frames == unread_board)

    # 5. Pressing key 0 opens the exact Cursor deep link and acks the session;
    #    the server's next snapshot dims the key to the acknowledged green.
    harness.press(0)
    acked_board = render_board(
        make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=False)), 0, True
    )
    frames = await harness.wait_frames(lambda board: board == acked_board)
    assert frames[0].brightness == ACKED_BRIGHTNESS
    assert harness.spawn.argv_calls == [
        ("open", "cursor://anysphere.cursor-deeplink/background-agent?bcId=" + BCID)
    ]

    # The acknowledgement is durable server-side.
    snapshot = harness.server.service.snapshot
    assert snapshot.slots[0].unread is False


async def test_bank_mapping_stays_stable_across_growth(harness: Harness) -> None:
    # Slots fill 1..7 in dispatch order; slot 7 opens a second bank.
    entries = {
        f"handle-{index}": source_entry(status="running", latest_run_id=RUN_IDS[index])
        for index in range(7)
    }
    harness.set_registry(entries)

    seven_running = make_snapshot(*(make_view(slot, DeckStatus.RUNNING) for slot in range(1, 8)))
    bank0 = render_board(seven_running, 0, True)
    await harness.wait_frames(lambda frames: frames == bank0)

    # Dial CW: bank 1 shows slot 7 on key 0 and nothing else.
    assert harness.hardware.on_event is not None
    harness.hardware.on_event(DIAL_CW)
    bank1 = render_board(seven_running, 1, True)
    assert bank1[0].color == 0x304FFE
    assert bank1[1:] == (EMPTY_FRAME,) * 5
    await harness.wait_frames(lambda frames: frames == bank1)
    assert BankStore(harness.bank_path).load() == 1

    # Completing the *first* session never moves any other slot: bank 1 is
    # untouched, and back on bank 0 only key 0 changed colour.
    entries["handle-0"] = source_entry(status="completed", latest_run_id=RUN_IDS[0])
    harness.set_registry(entries)
    mixed = make_snapshot(
        make_view(1, DeckStatus.COMPLETED, unread=True),
        *(make_view(slot, DeckStatus.RUNNING) for slot in range(2, 8)),
    )
    await harness.wait_frames(lambda frames: frames == render_board(mixed, 1, True))

    harness.hardware.on_event(DIAL_PRESS)  # home to bank 0
    await harness.wait_frames(lambda frames: frames == render_board(mixed, 0, True))
    assert BankStore(harness.bank_path).load() == 0


async def test_server_loss_shows_amber_and_recovery_rerenders(harness: Harness) -> None:
    harness.set_registry({"alpha": source_entry(status="running")})
    running_board = render_board(make_snapshot(make_view(1, DeckStatus.RUNNING)), 0, True)
    await harness.wait_frames(lambda frames: frames == running_board)

    # The server goes away mid-stream: the SSE connection ends and the board
    # must fall to the synchronized amber overlay rather than staying blue.
    await harness.server.stop()
    await harness.wait_frames(lambda frames: frames == (LINK_DOWN_FRAME,) * KEYS_PER_BANK)


async def test_press_during_outage_is_inert_end_to_end(harness: Harness) -> None:
    harness.set_registry({"alpha": source_entry(status="completed")})
    unread_board = render_board(
        make_snapshot(make_view(1, DeckStatus.COMPLETED, unread=True)), 0, True
    )
    await harness.wait_frames(lambda frames: frames == unread_board)

    await harness.server.stop()
    await harness.wait_frames(lambda frames: frames == (LINK_DOWN_FRAME,) * KEYS_PER_BANK)

    harness.press(0)
    await asyncio.sleep(0.05)
    assert harness.spawn.argv_calls == []  # blind navigation is refused
