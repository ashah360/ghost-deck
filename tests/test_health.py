"""Health file: atomic private writes, exact fields, transitions, heartbeat."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ghost_deck.mac.health import (
    HEALTH_VERSION,
    HEARTBEAT_INTERVAL,
    ClientState,
    HealthPublisher,
    HealthWriter,
    LinkState,
    MacHealth,
    TunnelHealth,
    default_health_path,
)
from ghost_deck.mac.tunnel import TunnelState


def make_health(**overrides: object) -> MacHealth:
    base: dict[str, object] = {
        "health_version": HEALTH_VERSION,
        "pid": 4242,
        "updated_at": 1_785_000_000.0,
        "client": ClientState.RUNNING,
        "feed": LinkState.UP,
        "feed_reason": None,
        "pad": LinkState.UP,
        "tunnel": TunnelHealth.UP,
        "bank": 0,
        "bank_label": "Agents 1-6",
        "revision": 7,
        "last_error": None,
    }
    base.update(overrides)
    return MacHealth.model_validate(base)


class RecordingSink:
    def __init__(self) -> None:
        self.documents: list[MacHealth] = []

    def write(self, health: MacHealth) -> bool:
        self.documents.append(health)
        return True

    @property
    def last(self) -> MacHealth:
        assert self.documents
        return self.documents[-1]


class ManualTicker:
    """An injected heartbeat ticker the test advances explicitly."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._event = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        await self._event.wait()
        self._event.clear()

    def tick(self) -> None:
        self._event.set()


def make_publisher(
    sink: RecordingSink,
    *,
    clock: Callable[[], float] = lambda: 1_785_000_000.0,
    sleep: ManualTicker | None = None,
    tunnel: TunnelHealth = TunnelHealth.DISABLED,
) -> HealthPublisher:
    return HealthPublisher(sink, clock=clock, sleep=sleep, pid=4242, tunnel=tunnel)


# -- model ---------------------------------------------------------------------------


def test_document_fields_are_exactly_the_contract() -> None:
    document = json.loads(make_health().model_dump_json())
    assert set(document) == {
        "health_version",
        "pid",
        "updated_at",
        "client",
        "feed",
        "feed_reason",
        "pad",
        "tunnel",
        "bank",
        "bank_label",
        "revision",
        "last_error",
    }


def test_default_path_is_the_mac_application_support_location(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = tmp_path / "Library" / "Application Support" / "Ghost Deck" / "health.json"
    assert default_health_path() == expected


# -- writer --------------------------------------------------------------------------


def test_writer_creates_private_directory_and_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "health.json"
    assert HealthWriter(path).write(make_health()) is True

    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    parsed = MacHealth.model_validate_json(path.read_text("utf-8"))
    assert parsed == make_health()


def test_writer_survives_replacement_with_same_permissions(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    writer = HealthWriter(path)
    assert writer.write(make_health(revision=1))
    os.chmod(path, 0o644)  # simulate outside tampering
    assert writer.write(make_health(revision=2))

    # The replacement is a fresh 0600 inode; no temp file remains.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert MacHealth.model_validate_json(path.read_text("utf-8")).revision == 2
    assert list(tmp_path.iterdir()) == [path]


def test_writer_never_chmods_a_preexisting_parent(tmp_path: Path) -> None:
    path = tmp_path / "health.json"  # tmp_path exists and is caller-owned
    before = stat.S_IMODE(tmp_path.stat().st_mode)
    assert HealthWriter(path).write(make_health())
    assert stat.S_IMODE(tmp_path.stat().st_mode) == before


def test_writer_failure_is_logged_and_survived(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", "utf-8")
    writer = HealthWriter(blocker / "health.json")

    assert writer.write(make_health()) is False
    assert "could not write the health file" in caplog.text


def test_writer_ignores_a_preplanted_permissive_fixed_temp(tmp_path: Path) -> None:
    # The review-reproduced attack: a pre-existing `health.json.tmp` with
    # mode 0644 used to survive O_CREAT|O_TRUNC and become the final file's
    # mode. The temp inode must be fresh and unpredictable, and the final
    # file must be 0600 regardless of anything pre-planted.
    path = tmp_path / "health.json"
    planted = tmp_path / "health.json.tmp"
    planted.write_text("planted", "utf-8")
    os.chmod(planted, 0o644)

    assert HealthWriter(path).write(make_health()) is True

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert planted.read_text("utf-8") == "planted"  # never used, never truncated
    assert MacHealth.model_validate_json(path.read_text("utf-8")) == make_health()


def test_writer_replaces_a_symlinked_health_path_without_following_it(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("victim content", "utf-8")
    path = tmp_path / "health.json"
    path.symlink_to(victim)

    assert HealthWriter(path).write(make_health()) is True

    # The rename replaced the symlink itself; the target was never written.
    assert victim.read_text("utf-8") == "victim content"
    assert not path.is_symlink()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert MacHealth.model_validate_json(path.read_text("utf-8")) == make_health()


def test_writer_repeated_and_concurrent_writes_stay_private_and_clean(
    tmp_path: Path,
) -> None:
    import threading

    path = tmp_path / "health.json"
    writer = HealthWriter(path)

    def hammer(start: int) -> None:
        for revision in range(start, start + 25):
            writer.write(make_health(revision=revision))

    threads = [threading.Thread(target=hammer, args=(base,)) for base in (0, 1000, 2000)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # The final file is private and a complete valid document (atomic
    # replacement means a reader can never observe a torn write), and no
    # temp inode survives any of the 75 replacements.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    MacHealth.model_validate_json(path.read_text("utf-8"))
    assert [entry.name for entry in tmp_path.iterdir()] == ["health.json"]


def test_writer_unlinks_the_temp_inode_when_the_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "health.json"

    def broken_replace(src: object, dst: object) -> None:
        raise OSError("replace refused")

    monkeypatch.setattr(os, "replace", broken_replace)
    assert HealthWriter(path).write(make_health()) is False
    assert list(tmp_path.iterdir()) == []  # no temp litter on failure


# -- publisher transitions -------------------------------------------------------------


def test_initial_state_is_starting_and_everything_down() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    document = publisher.current()

    assert document.client is ClientState.STARTING
    assert document.feed is LinkState.DOWN
    assert document.pad is LinkState.DOWN
    assert document.tunnel is TunnelHealth.DISABLED
    assert document.revision is None
    assert sink.documents == []  # nothing written until a transition or heartbeat


def test_every_transition_writes_immediately() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink, tunnel=TunnelHealth.STARTING)

    publisher.set_client(ClientState.RUNNING)
    assert sink.last.client is ClientState.RUNNING

    publisher.set_tunnel(TunnelState.UP)
    assert sink.last.tunnel is TunnelHealth.UP

    publisher.set_feed_up(revision=12)
    feed_up = sink.last
    assert feed_up.feed is LinkState.UP
    assert feed_up.revision == 12

    publisher.set_pad(True)
    pad_up = sink.last
    assert pad_up.pad is LinkState.UP

    publisher.set_bank(1, "Agents 7-12")
    assert sink.last.bank == 1
    assert sink.last.bank_label == "Agents 7-12"

    publisher.set_feed_down("stale")
    feed_down = sink.last
    assert feed_down.feed is LinkState.DOWN
    assert feed_down.feed_reason == "stale"
    assert feed_down.revision == 12  # the last accepted revision is retained

    publisher.set_pad(False)
    pad_down = sink.last
    assert pad_down.pad is LinkState.DOWN

    publisher.set_tunnel(TunnelState.DOWN, error="ssh exited with code 255")
    tunnel_down = sink.last
    assert tunnel_down.tunnel is TunnelHealth.DOWN
    assert tunnel_down.last_error == "ssh exited with code 255"

    publisher.set_error("hardware-thread-exited")
    assert sink.last.last_error == "hardware-thread-exited"

    assert len(sink.documents) == 9  # one write per actual transition


def test_unchanged_values_do_not_rewrite() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    publisher.set_client(ClientState.RUNNING)
    publisher.set_feed_up(revision=3)
    writes = len(sink.documents)

    publisher.set_client(ClientState.RUNNING)
    publisher.set_feed_up(revision=3)
    publisher.set_pad(False)  # already down
    publisher.set_bank(0, "Agents 1-6")  # already there
    assert len(sink.documents) == writes


def test_new_revision_alone_writes() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    publisher.set_feed_up(revision=3)
    publisher.set_feed_up(revision=4)
    assert sink.last.revision == 4
    assert len(sink.documents) == 2


def test_repeated_feed_down_with_new_reason_writes() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    publisher.set_feed_down("stale")
    publisher.set_feed_down("stale")
    publisher.set_feed_down("unauthorized")
    assert [doc.feed_reason for doc in sink.documents] == ["stale", "unauthorized"]


def test_confirmed_tunnel_up_retires_the_tunnels_own_stale_error() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink, tunnel=TunnelHealth.STARTING)
    publisher.set_tunnel(TunnelState.DOWN, error="ssh exited with code 255")
    assert sink.last.last_error == "ssh exited with code 255"

    publisher.set_tunnel(TunnelState.UP)
    up = sink.last
    assert up.tunnel is TunnelHealth.UP
    assert up.last_error is None  # GD ✓ never displays an old tunnel failure


def test_tunnel_up_never_retires_another_subsystems_error() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink, tunnel=TunnelHealth.STARTING)
    publisher.set_error("hardware-thread-exited")
    publisher.set_tunnel(TunnelState.UP)
    assert sink.last.last_error == "hardware-thread-exited"


# -- heartbeat -------------------------------------------------------------------------


async def test_heartbeat_writes_on_cadence_with_injected_clock_and_ticker() -> None:
    sink = RecordingSink()
    now = 1_785_000_000.0
    ticker = ManualTicker()
    publisher = make_publisher(sink, clock=lambda: now, sleep=ticker)
    task = asyncio.create_task(publisher.run())
    try:
        for step in range(1, 4):
            await asyncio.sleep(0)  # let the loop reach the ticker
            now = 1_785_000_000.0 + step
            ticker.tick()
            deadline = time.monotonic() + 5.0
            while len(sink.documents) < step and time.monotonic() < deadline:
                await asyncio.sleep(0.005)

        assert [doc.updated_at for doc in sink.documents] == [
            1_785_000_001.0,
            1_785_000_002.0,
            1_785_000_003.0,
        ]
        # Every heartbeat waited the advertised interval.
        assert all(delay == HEARTBEAT_INTERVAL for delay in ticker.delays)
        assert HEARTBEAT_INTERVAL <= 2.0  # "at least every 2 seconds"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# -- shutdown --------------------------------------------------------------------------


def test_clean_shutdown_writes_stopped_exactly_once() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    publisher.set_client(ClientState.RUNNING)

    publisher.publish_stopped(exit_code=0)
    assert sink.last.client is ClientState.STOPPED
    writes = len(sink.documents)

    # Nothing after the terminal write mutates the file — not another
    # publish_stopped, not a late transition.
    publisher.publish_stopped(exit_code=0)
    publisher.set_feed_down("late")
    publisher.set_error("late")
    assert len(sink.documents) == writes


def test_failed_shutdown_writes_failed() -> None:
    sink = RecordingSink()
    publisher = make_publisher(sink)
    publisher.set_client(ClientState.RUNNING)
    publisher.set_error("hardware-thread-exited")

    publisher.publish_stopped(exit_code=1)
    assert sink.last.client is ClientState.FAILED
    assert sink.last.last_error == "hardware-thread-exited"


async def test_heartbeat_stops_after_terminal_write() -> None:
    sink = RecordingSink()
    ticker = ManualTicker()
    publisher = make_publisher(sink, sleep=ticker)
    task = asyncio.create_task(publisher.run())
    await asyncio.sleep(0)

    publisher.publish_stopped(exit_code=0)
    writes = len(sink.documents)
    ticker.tick()
    await asyncio.wait_for(task, timeout=5.0)  # the loop exits on its own
    assert len(sink.documents) == writes  # and never wrote again


# -- privacy ---------------------------------------------------------------------------


def test_document_never_carries_sensitive_material() -> None:
    """The serialized document holds coarse state only, even fully populated."""
    sink = RecordingSink()
    publisher = make_publisher(sink, tunnel=TunnelHealth.STARTING)
    publisher.set_client(ClientState.RUNNING)
    publisher.set_tunnel(TunnelState.UP)
    publisher.set_feed_up(revision=42)
    publisher.set_pad(True)
    publisher.set_bank(2, "Agents 13-18")
    publisher.set_feed_down("connect-failed (ClientConnectorError)")
    publisher.set_error("ssh exited with code 255")

    document = json.loads(sink.last.model_dump_json())
    forbidden = {
        "token",
        "prompt",
        "path",
        "handle",
        "repo",
        "session",
        "snapshot",
        "destination",
        "bcid",
        "bc_id",
        "url",
        "slots",
    }
    for key in document:
        assert not any(marker in key.lower() for marker in forbidden)
    # And the values carry no host/user material either: every string value
    # is one of the closed vocabularies or a named non-secret reason.
    text = json.dumps(document)
    assert "ghost@" not in text
    assert "Bearer" not in text
