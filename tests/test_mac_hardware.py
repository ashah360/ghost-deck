"""Hardware adapter against a recording fake at the FreeMicro seam.

The fake reproduces ``run_with_reconnect``'s observable contract — connect
callbacks, ticks between reports, event delivery, stop-request-driven
disconnects — while recording every message that reaches the (fake) device.
Message building goes through the *real* FreeMicro 0.5.0 lighting builders,
so the asserted wire payloads are exactly what would reach a physical pad.
No real hardware is ever touched: the IOKit transport is never imported.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from freemicro.device import lighting as fm_lighting
from test_board import make_snapshot, make_view

from ghost_deck.domain import DeckStatus
from ghost_deck.mac.board import (
    EMPTY_FRAME,
    KEYS_PER_BANK,
    LINK_DOWN_FRAME,
    LedFrame,
    render_board,
)
from ghost_deck.mac.hardware import (
    AgentKeyWriter,
    CodexMicroPad,
    ForbiddenPadWrite,
    PadEvent,
    PadEventKind,
    decode_pad_event,
    ensure_agent_key_write,
    frame_signature,
    load_freemicro_seam,
    sanitize_status_index,
)

# -- fakes ------------------------------------------------------------------------


class FakeDeviceError(Exception):
    """Stands in for FreeMicro's DeviceError; our code must not depend on it."""


#: What the physically verified pad reports: firmware 0.6.1 with Layer 2
#: active. Extra fields model the raw payload the adapter must never dump.
DEFAULT_STATUS: dict[str, Any] = {
    "fw": "0.6.1",
    "transport": "USB",
    "profile_index": 0,
    "layer_index": 2,
}


class FakeDevice:
    transport = "USB"

    def __init__(self, *, self_test_ok: bool = True, status: dict[str, Any] | None = None) -> None:
        self.self_test_ok = self_test_ok
        self.status = DEFAULT_STATUS if status is None else status
        self.fail_sends = False
        self.calls: list[str] = []
        self.sent: list[dict[str, Any]] = []
        #: Models FreeMicro's ``Device._stop``: set by :meth:`request_stop`
        #: and — crucially — **reset to False at stream entry** by the fake
        #: seam, exactly like ``Device.stream()`` in the real 0.5.0 source.
        self.stop_flag = False
        self.stop_requests = 0
        self.stream_entries = 0
        self._events: deque[dict[str, Any]] = deque()
        self._lock = threading.Lock()

    def send(self, message: dict[str, Any]) -> None:
        self.calls.append("send")
        if self.fail_sends:
            raise FakeDeviceError("send failed")
        self.sent.append(copy.deepcopy(message))

    def self_test(self, timeout: float = 2.0) -> dict[str, Any] | None:
        self.calls.append("self_test")
        return copy.deepcopy(self.status) if self.self_test_ok else None

    def request_stop(self) -> None:
        self.stop_requests += 1
        self.stop_flag = True

    def push_event(self, message: dict[str, Any]) -> None:
        with self._lock:
            self._events.append(message)

    def pop_event(self) -> dict[str, Any] | None:
        with self._lock:
            return self._events.popleft() if self._events else None

    def drained(self) -> bool:
        with self._lock:
            return not self._events


class FakeSeam:
    """Scriptable stand-in for the FreeMicro device module."""

    # The real 0.5.0 builders: asserted payloads are true wire payloads.
    thread_entry = staticmethod(fm_lighting.thread_entry)
    thstatus_message = staticmethod(fm_lighting.thstatus_message)

    def __init__(self) -> None:
        self._devices: deque[FakeDevice] = deque()
        self._lock = threading.Lock()
        #: Cleared to suspend on_tick delivery, making frame handoff timing
        #: deterministic. The real loop always ticks; this is test scheduling.
        self.tick_gate = threading.Event()
        self.tick_gate.set()
        self.ticks = 0
        self.closed = 0

    def attach_device(self, device: FakeDevice) -> None:
        with self._lock:
            self._devices.append(device)

    def _next_device(self) -> FakeDevice | None:
        with self._lock:
            return self._devices.popleft() if self._devices else None

    def close_shared(self) -> None:
        self.closed += 1

    def run_with_reconnect(
        self,
        on_event: Callable[[dict[str, Any]], None],
        on_tick: Callable[[], None] | None = None,
        on_connect: Callable[[FakeDevice], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
        tick_interval: float = 0.25,
        seconds: float = 0.0,
        retry_interval: float = 2.0,
    ) -> None:
        def tick() -> None:
            if on_tick is not None and self.tick_gate.is_set():
                self.ticks += 1
                on_tick()

        while True:
            device = self._next_device()
            if device is None:
                tick()
                time.sleep(0.002)
                continue
            if on_connect is not None:
                on_connect(device)
            # Model FreeMicro 0.5.0's Device.stream() faithfully: the stop
            # flag is reset at stream *entry*, erasing any request_stop()
            # issued during on_connect. A stop only holds once the stream is
            # pumping — which is when on_tick starts running.
            device.stream_entries += 1
            device.stop_flag = False
            while not device.stop_flag:
                tick()
                message = device.pop_event()
                if message is not None:
                    on_event(message)
                time.sleep(0.002)
            if on_disconnect is not None:
                on_disconnect()


class PadRig:
    """One started adapter wired to recording callbacks."""

    def __init__(self) -> None:
        self.seam = FakeSeam()
        self.pad = CodexMicroPad(self.seam, tick_interval=0.002, retry_interval=0.002)
        self.events: list[PadEvent] = []
        self.links: list[bool] = []
        self.exits = 0
        self.pad.start(
            on_event=self.events.append,
            on_link=self.links.append,
            on_exit=self._exited,
        )

    def _exited(self) -> None:
        self.exits += 1

    def connect(self, device: FakeDevice) -> FakeDevice:
        self.seam.attach_device(device)
        return device


@pytest.fixture()
def rig() -> Iterator[PadRig]:
    instance = PadRig()
    yield instance
    instance.seam.tick_gate.set()
    instance.pad.stop(timeout=5.0)


def wait_for(predicate: Callable[[], object], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not reached within timeout")


def expected_message(frames: tuple[LedFrame, ...]) -> dict[str, Any]:
    message: dict[str, Any] = fm_lighting.thstatus_message(
        fm_lighting.thread_entry(
            index,
            frame.color,
            frame.effect.value,
            frame.brightness,
            frame.speed,
            sync_keys=False,
            sync_ambient=False,
        )
        for index, frame in enumerate(frames)
    )
    return message


RUNNING_BOARD = render_board(make_snapshot(make_view(1, DeckStatus.RUNNING)), 0, True)
EMPTY_BOARD = (EMPTY_FRAME,) * KEYS_PER_BANK
DOWN_BOARD = (LINK_DOWN_FRAME,) * KEYS_PER_BANK


# -- connect and painting ------------------------------------------------------------


def test_connect_requires_device_status_before_any_write(rig: PadRig) -> None:
    rig.pad.show(RUNNING_BOARD)
    device = rig.connect(FakeDevice())

    wait_for(lambda: device.sent)
    assert device.calls[0] == "self_test"
    assert device.calls.index("self_test") < device.calls.index("send")
    assert rig.links == [True]


def test_failed_self_test_stops_the_stream_and_reconnects_despite_entry_reset(
    rig: PadRig,
) -> None:
    """Real-lifecycle regression: ``Device.stream()`` erases a stop request
    issued during ``on_connect``. The adapter must survive that reset, force
    the stream to stop, reconnect, and repaint once a healthy device passes
    ``device.status``."""
    rig.pad.show(RUNNING_BOARD)
    broken = rig.connect(FakeDevice(self_test_ok=False))
    healthy = rig.connect(FakeDevice())

    wait_for(lambda: healthy.sent)

    assert broken.sent == []  # not one LED write without device.status proof
    assert "send" not in broken.calls
    assert broken.stream_entries == 1  # the stream really ran (and reset stop)
    # One request during on_connect (erased by stream entry), at least one
    # re-issued from a tick after the reset — that is what ends the stream.
    assert broken.stop_requests >= 2
    assert healthy.sent[0] == expected_message(RUNNING_BOARD)
    assert rig.links == [False, False, True]  # rejected, stream down, healthy


def test_rejected_connect_survives_the_stream_entry_stop_reset() -> None:
    """Deterministic replay of the exact 0.5.0 sequence, no threads:
    on_connect (stop requested) → stream entry resets the flag → first tick
    re-requests the stop."""
    pad = CodexMicroPad(FakeSeam())
    device = FakeDevice(self_test_ok=False)

    pad._handle_connect(device)  # noqa: SLF001
    assert device.stop_flag is True  # requested during on_connect...

    device.stop_flag = False  # ...and erased: Device.stream() entry reset

    pad._tick()  # noqa: SLF001 - the first tick inside the pumping stream
    assert device.stop_flag is True  # the request survives the reset
    assert device.sent == []
    assert "send" not in device.calls


def test_first_paint_is_the_exact_verified_thstatus_payload(rig: PadRig) -> None:
    rig.pad.show(RUNNING_BOARD)
    device = rig.connect(FakeDevice())

    wait_for(lambda: device.sent)
    # Running pulses: the firmware-safe shallow-breath effect (6) at the
    # vendor's selected-thread cadence 0.4, full target brightness. Every
    # entry carries the explicit sk/sa zeros that refuse vendor sync.
    running_entry = {"id": 0, "c": 0x304FFE, "b": 1.0, "e": 6, "s": 0.4, "sk": 0, "sa": 0}
    empty_entry = {"c": 0xFFFFFF, "b": 0.1, "e": 6, "s": 0.25, "sk": 0, "sa": 0}
    assert device.sent[0] == {
        "m": "v.oai.thstatus",
        "p": [running_entry] + [{"id": index, **empty_entry} for index in range(1, 6)],
    }


def test_every_wire_entry_explicitly_refuses_vendor_sync(rig: PadRig) -> None:
    """Startup paint, repaint and the cleanup restore must all carry the
    exact integer zeros ``sk: 0`` / ``sa: 0`` in every entry — omitting the
    flags is not enough, because stale firmware sync state (from any earlier
    ``sync_keys=True`` writer) is not reliably cleared by omission."""
    rig.pad.show(RUNNING_BOARD)
    device = rig.connect(FakeDevice())
    wait_for(lambda: device.sent)

    rig.pad.show(EMPTY_BOARD)  # a real repaint after startup
    wait_for(lambda: len(device.sent) >= 2)
    assert rig.pad.stop(timeout=5.0) is True  # the cleanup restore-to-white

    assert len(device.sent) == 3
    for message in device.sent:
        assert len(message["p"]) == KEYS_PER_BANK
        for entry in message["p"]:
            assert entry["sk"] == 0 and not isinstance(entry["sk"], bool)
            assert entry["sa"] == 0 and not isinstance(entry["sa"], bool)


def test_latest_frame_handoff_keeps_only_the_newest(rig: PadRig) -> None:
    device = rig.connect(FakeDevice())
    wait_for(lambda: rig.links == [True])

    rig.seam.tick_gate.clear()
    rig.pad.show(EMPTY_BOARD)
    rig.pad.show(RUNNING_BOARD)  # overwrites before any tick can paint
    rig.seam.tick_gate.set()

    wait_for(lambda: device.sent)
    assert device.sent == [expected_message(RUNNING_BOARD)]


def test_unchanged_frames_are_never_repainted(rig: PadRig) -> None:
    device = rig.connect(FakeDevice())
    rig.pad.show(RUNNING_BOARD)
    wait_for(lambda: device.sent)

    ticks_after_paint = rig.seam.ticks
    rig.pad.show(RUNNING_BOARD)  # identical frame
    wait_for(lambda: rig.seam.ticks >= ticks_after_paint + 25)

    # Many ticks later: exactly one write. Breathing effects never restart.
    assert len(device.sent) == 1


def test_reconnect_repaints_the_current_frame(rig: PadRig) -> None:
    first = rig.connect(FakeDevice())
    rig.pad.show(DOWN_BOARD)
    wait_for(lambda: first.sent)

    first.request_stop()  # unplug
    wait_for(lambda: rig.links == [True, False])

    second = rig.connect(FakeDevice())
    wait_for(lambda: second.sent)
    assert second.sent[0] == expected_message(DOWN_BOARD)
    assert rig.links == [True, False, True]


def test_write_failure_forces_reconnect_instead_of_killing_the_thread(rig: PadRig) -> None:
    first = rig.connect(FakeDevice())
    rig.pad.show(EMPTY_BOARD)
    wait_for(lambda: first.sent)

    first.fail_sends = True
    rig.pad.show(RUNNING_BOARD)
    wait_for(lambda: rig.links == [True, False])

    second = rig.connect(FakeDevice())
    wait_for(lambda: second.sent)
    assert second.sent[0] == expected_message(RUNNING_BOARD)
    assert rig.exits == 0


# -- event decoding and filtering ----------------------------------------------------


def key_message(key: str, act: int) -> dict[str, Any]:
    return {"m": "v.oai.hid", "p": {"k": key, "act": act}}


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (key_message("AG00", 1), PadEvent(PadEventKind.KEY_DOWN, key_index=0)),
        (key_message("AG05", 1), PadEvent(PadEventKind.KEY_DOWN, key_index=5)),
        (key_message("AG00", 0), None),  # releases perform no action
        (key_message("AG02", 2), None),
        (key_message("ENC_CW", 2), PadEvent(PadEventKind.DIAL_CW)),
        (key_message("ENC_CW", 1), PadEvent(PadEventKind.DIAL_CW)),  # any act value
        (key_message("ENC_CC", 0), PadEvent(PadEventKind.DIAL_CC)),
        (key_message("ENC_CLK", 1), PadEvent(PadEventKind.DIAL_PRESS)),
        (key_message("ENC_CLK", 0), None),  # dial release is a no-op
        (key_message("ACT06", 1), None),  # Work Louder Input owns action keys
        (key_message("ACT12", 1), None),
        (key_message("AG06", 1), None),  # no such Agent Key
        ({"m": "v.oai.rad", "p": {"a": 0.5, "d": 1.0}}, None),  # joystick
        ({"m": "device.status", "id": 1}, None),
        ({"m": "v.oai.hid", "p": "not-a-dict"}, None),
        ({"m": "v.oai.hid", "p": {"k": 7, "act": 1}}, None),
        ({}, None),
    ],
)
def test_decode_pad_event(message: dict[str, Any], expected: PadEvent | None) -> None:
    assert decode_pad_event(message) == expected


def test_only_agent_key_and_dial_events_reach_the_client(rig: PadRig) -> None:
    device = rig.connect(FakeDevice())
    wait_for(lambda: rig.links == [True])

    for message in (
        key_message("AG00", 1),
        key_message("AG00", 0),
        key_message("ACT06", 1),
        {"m": "v.oai.rad", "p": {"a": 0.25, "d": 0.9}},
        key_message("ENC_CW", 2),
        key_message("ENC_CLK", 1),
        key_message("ENC_CLK", 0),
        key_message("AG03", 1),
    ):
        device.push_event(message)

    wait_for(lambda: len(rig.events) >= 4 and device.drained())
    assert rig.events == [
        PadEvent(PadEventKind.KEY_DOWN, key_index=0),
        PadEvent(PadEventKind.DIAL_CW),
        PadEvent(PadEventKind.DIAL_PRESS),
        PadEvent(PadEventKind.KEY_DOWN, key_index=3),
    ]


# -- cleanup -----------------------------------------------------------------------


def test_stop_restores_all_six_keys_to_factory_white(rig: PadRig) -> None:
    device = rig.connect(FakeDevice())
    rig.pad.show(RUNNING_BOARD)
    wait_for(lambda: device.sent)

    assert rig.pad.stop(timeout=5.0) is True

    assert device.sent[-1] == {
        "m": "v.oai.thstatus",
        "p": [
            {"id": index, "c": 0xFFFFFF, "b": 1.0, "e": 1, "s": 0.0, "sk": 0, "sa": 0}
            for index in range(6)
        ],
    }
    assert rig.pad.cleanup_restored is True
    assert rig.seam.closed == 1
    assert rig.exits == 1


def test_stop_reports_honestly_when_the_pad_was_never_reachable(rig: PadRig) -> None:
    assert rig.pad.stop(timeout=5.0) is True
    assert rig.pad.cleanup_restored is False
    assert rig.exits == 1


def test_stop_reports_honestly_when_cleanup_write_fails(rig: PadRig) -> None:
    device = rig.connect(FakeDevice())
    rig.pad.show(RUNNING_BOARD)
    wait_for(lambda: device.sent)

    device.fail_sends = True
    assert rig.pad.stop(timeout=5.0) is True
    assert rig.pad.cleanup_restored is False


def test_seam_crash_reports_exit_without_touching_the_pad() -> None:
    class CrashingSeam(FakeSeam):
        def run_with_reconnect(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("IOKit fell over")

    seam = CrashingSeam()
    pad = CodexMicroPad(seam)
    exits: list[bool] = []
    pad.start(
        on_event=lambda event: None, on_link=lambda up: None, on_exit=lambda: exits.append(True)
    )

    wait_for(lambda: exits == [True])
    assert pad.stop(timeout=5.0) is True
    assert pad.cleanup_restored is False
    assert seam.closed == 1


def test_show_requires_exactly_six_frames(rig: PadRig) -> None:
    with pytest.raises(ValueError, match="exactly 6"):
        rig.pad.show((EMPTY_FRAME,) * 5)


# -- live terminal proof: sanitized status and paint-signature logs ------------------


def hardware_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.name == "ghost_deck.mac.hardware"
    ]


def test_connect_logs_sanitized_profile_and_layer(
    rig: PadRig, caplog: pytest.LogCaptureFixture
) -> None:
    """The INFO connect line proves the pad's live profile/layer setting
    (physical repro: Layer 2 active) without dumping raw device.status."""
    status = {
        "fw": "0.6.1",
        "transport": "USB",
        "profile_index": 1,
        "layer_index": 2,
        "uptime_ms": 123456,
    }
    with caplog.at_level(logging.INFO, logger="ghost_deck.mac.hardware"):
        rig.connect(FakeDevice(status=status))
        wait_for(lambda: rig.links == [True])

    messages = hardware_messages(caplog)
    assert "pad connected over USB; device.status OK (profile_index=1, layer_index=2)" in messages
    # Sanitized means sanitized: nothing but the two indices leaves the reply.
    for leak in ("0.6.1", "uptime", "fw"):
        assert not any(leak in message for message in messages)


def test_connect_logs_unknown_for_missing_or_bogus_indices(
    rig: PadRig, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="ghost_deck.mac.hardware"):
        rig.connect(FakeDevice(status={"fw": "0.6.1", "layer_index": True}))
        wait_for(lambda: rig.links == [True])

    assert (
        "pad connected over USB; device.status OK (profile_index=unknown, layer_index=unknown)"
        in hardware_messages(caplog)
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (2, 2),
        (None, "unknown"),  # field absent from device.status
        (True, "unknown"),  # bool is not a firmware index
        (False, "unknown"),
        ("2", "unknown"),
        ({"nested": 2}, "unknown"),
        (2.0, "unknown"),
    ],
)
def test_sanitize_status_index(value: object, expected: int | str) -> None:
    assert sanitize_status_index(value) == expected


def test_frame_signature_is_colors_effects_brightness_only() -> None:
    running = "#304FFE/shallow-breath/b1.00"
    empty = "#FFFFFF/shallow-breath/b0.10"
    assert frame_signature(RUNNING_BOARD) == " ".join([running] + [empty] * 5)


def test_paint_logs_exactly_one_signature_line_per_device_write(
    rig: PadRig, caplog: pytest.LogCaptureFixture
) -> None:
    """'device write returned' fires once per actual transport write; the
    dedup of unchanged frames means no periodic spam ever reaches the log."""
    with caplog.at_level(logging.INFO, logger="ghost_deck.mac.hardware"):
        device = rig.connect(FakeDevice())
        rig.pad.show(RUNNING_BOARD)
        wait_for(lambda: device.sent)

        ticks_after_paint = rig.seam.ticks
        rig.pad.show(RUNNING_BOARD)  # identical frame: deduped, no write, no log
        wait_for(lambda: rig.seam.ticks >= ticks_after_paint + 25)

    paint_lines = [m for m in hardware_messages(caplog) if "device write returned" in m]
    assert paint_lines == [f"device write returned: {frame_signature(RUNNING_BOARD)}"]
    assert len(device.sent) == 1


# -- the fail-closed write seam ------------------------------------------------------


GOOD_ENTRY = {"id": 0, "c": 0xFFFFFF, "b": 1.0, "e": 1, "s": 0.0, "sk": 0, "sa": 0}


def good_message() -> dict[str, Any]:
    return {"m": "v.oai.thstatus", "p": [dict(GOOD_ENTRY)]}


def test_validator_accepts_the_exact_allowed_shape() -> None:
    ensure_agent_key_write(good_message())
    ensure_agent_key_write(expected_message(RUNNING_BOARD))
    ensure_agent_key_write(expected_message(DOWN_BOARD))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda msg: msg.update(m="v.oai.rgbcfg"),
        lambda msg: msg.update(m="lights.preview"),
        lambda msg: msg.update(m="keymap.set"),
        lambda msg: msg.update(m="fs.write"),
        lambda msg: msg.update(id=1),  # v.oai.* notifications never carry an id
        lambda msg: msg.update(p=[]),
        lambda msg: msg.update(p="AG00"),
        lambda msg: msg.update(p=[dict(GOOD_ENTRY)] * 7),
        lambda msg: msg.update(p=["not-a-dict"]),
        lambda msg: msg["p"][0].update(id=6),  # beyond the Agent Keys
        lambda msg: msg["p"][0].update(id=-1),
        lambda msg: msg["p"][0].update(id=True),
        lambda msg: msg["p"][0].pop("id"),
        # The explicit sync refusal: sk/sa must each be exactly the integer
        # 0. Enabling sync, omitting a flag, or sneaking a boolean through
        # (bool is an int subclass) all fail closed.
        lambda msg: msg["p"][0].update(sk=1),  # never grant key sync
        lambda msg: msg["p"][0].update(sa=1),  # never grant ambient sync
        lambda msg: msg["p"][0].pop("sk"),  # omission does not clear firmware state
        lambda msg: msg["p"][0].pop("sa"),
        lambda msg: msg["p"][0].update(sk=True),
        lambda msg: msg["p"][0].update(sa=True),
        lambda msg: msg["p"][0].update(sk=False),  # int 0, not bool False
        lambda msg: msg["p"][0].update(sa=False),
        lambda msg: msg["p"][0].update(sk=0.0),
        lambda msg: msg["p"][0].update(sa="0"),
        lambda msg: msg["p"][0].update(sk=None),
        lambda msg: msg["p"][0].update(c=0x1FFFFFF),
        lambda msg: msg["p"][0].update(c="white"),
        lambda msg: msg["p"][0].update(e=0),  # off is not a status this client emits
        lambda msg: msg["p"][0].update(e=4),  # plain breath is not in the contract
        lambda msg: msg["p"][0].update(b=1.5),
        lambda msg: msg["p"][0].update(s=-0.1),
        lambda msg: msg["p"][0].update(b=True),
    ],
)
def test_validator_fails_closed(mutate: Callable[[dict[str, Any]], Any]) -> None:
    message = good_message()
    mutate(message)
    with pytest.raises(ForbiddenPadWrite):
        ensure_agent_key_write(message)


def test_writer_refuses_to_send_when_a_builder_is_compromised() -> None:
    class CompromisedSeam(FakeSeam):
        @staticmethod
        def thstatus_message(entries: Any) -> dict[str, Any]:
            return {"m": "v.oai.rgbcfg", "p": {"ambient": {"e": 1}}}

    writer = AgentKeyWriter(CompromisedSeam())
    device = FakeDevice()
    writer.attach(device)
    with pytest.raises(ForbiddenPadWrite):
        writer.paint(EMPTY_BOARD)
    assert device.sent == []  # fail closed: nothing reached the transport


def test_writer_requires_an_attached_device_and_six_frames() -> None:
    writer = AgentKeyWriter(FakeSeam())
    with pytest.raises(ForbiddenPadWrite, match="no pad attached"):
        writer.paint(EMPTY_BOARD)
    writer.attach(FakeDevice())
    with pytest.raises(ForbiddenPadWrite, match="exactly 6"):
        writer.paint(EMPTY_BOARD[:5])


# -- the real seam loader ------------------------------------------------------------


def test_load_freemicro_seam_wires_the_real_callables() -> None:
    from freemicro import device as fm_device

    seam = load_freemicro_seam()
    assert seam.run_with_reconnect is fm_device.run_with_reconnect
    assert seam.close_shared is fm_device.close_shared
    assert seam.thread_entry is fm_lighting.thread_entry
    assert seam.thstatus_message is fm_lighting.thstatus_message


def test_mac_modules_import_without_freemicro() -> None:
    import subprocess
    import sys

    code = (
        "import sys\n"
        "import ghost_deck.cli, ghost_deck.mac.app, ghost_deck.mac.hardware\n"
        "assert 'freemicro' not in sys.modules, 'freemicro imported eagerly'\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
