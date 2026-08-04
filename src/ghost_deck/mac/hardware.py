"""Narrow Codex Micro adapter over FreeMicro 0.5.0's proven transport.

Ghost Deck does not speak HID itself. It drives the pad through four
physically verified FreeMicro seams — ``run_with_reconnect`` (the non-seizing
IOKit open/reconnect loop), ``device.self_test`` (the ``device.status`` round
trip that is the only trustworthy write proof), and the ``thread_entry`` /
``thstatus_message`` builders for per-Agent-Key lighting. FreeMicro is
imported lazily inside :func:`load_freemicro_seam` so every server/core
command keeps working on platforms without IOKit, and no FreeMicro protocol
or device code is copied here.

The safety contract, enforced fail-closed at the single write seam:

- Only complete ``v.oai.thstatus`` notifications are ever sent, with entries
  restricted to Agent-Key ids 0-5 and the minimal ``{id, c, b, e, s}``
  fields plus a mandatory, explicit ``sk: 0`` / ``sa: 0`` pair. Every entry
  — startup, repaint, cleanup — is built with ``thread_entry(...,
  sync_keys=False, sync_ambient=False)``: physical testing on firmware
  0.6.1 showed that once a stray ``sync_keys=True`` write reaches the pad,
  merely *omitting* the flags later does not reliably clear that vendor
  sync state, which then flattens the six individual statuses. Ownership of
  lower-key/ambient synchronization is therefore refused explicitly on
  every write, and :func:`ensure_agent_key_write` rejects any entry whose
  ``sk``/``sa`` is omitted, boolean, or nonzero. No ``rgbcfg``,
  ``lights.preview``, firmware, keymap, filesystem, backlight, or underglow
  method can pass the validator.
- Writes happen only after a successful ``device.status`` round trip on the
  current connection; a failed round trip forces a reconnect instead.
- Only ``AG00``-``AG05`` and the top-left dial (``ENC_CLK``/``ENC_CW``/
  ``ENC_CC``) are decoded. Key actions fire on key-down only.

Threading model: the blocking IOKit/CF run loop lives on one dedicated
thread. The asyncio side hands frames in through a single latest-frame slot
(:meth:`CodexMicroPad.show` overwrites; the pad thread paints on its next
tick only when the frame actually changed, so breathing effects are never
restarted by redundant repaints) and receives decoded events through the
``on_event`` callback, which the orchestrator makes thread-safe. There are
no queues in this module at all.

On shutdown the thread restores all six Agent Keys to the factory-like full
solid white look while the pad is still reachable, and reports honestly when
it cannot.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from .board import FACTORY_WHITE_FRAME, KEYS_PER_BANK, LedFrame

_LOG = logging.getLogger("ghost_deck.mac.hardware")

#: The pad's vendor event method for keys and the dial (wire fact, verified).
EVENT_METHOD = "v.oai.hid"
#: The only lighting method this client is allowed to write.
STATUS_METHOD = "v.oai.thstatus"

AGENT_KEY_IDS: tuple[str, ...] = tuple(f"AG{index:02d}" for index in range(KEYS_PER_BANK))
DIAL_PRESS_ID = "ENC_CLK"
DIAL_CW_ID = "ENC_CW"
DIAL_CC_ID = "ENC_CC"

_ALLOWED_ENTRY_FIELDS = frozenset({"id", "c", "b", "e", "s", "sk", "sa"})
#: Vendor sync flags. Each entry must carry both, each exactly the integer 0:
#: this client never grants the firmware lower-key or ambient sync ownership.
_SYNC_FIELDS = ("sk", "sa")
#: Firmware effect ids this client may emit: solid (1) and shallow-breath (6).
_ALLOWED_EFFECT_IDS = frozenset({1, 6})

DEFAULT_TICK_INTERVAL = 0.1
DEFAULT_RETRY_INTERVAL = 1.0
DEFAULT_SELF_TEST_TIMEOUT = 2.0


class PadEventKind(StrEnum):
    KEY_DOWN = "key-down"
    DIAL_CW = "dial-cw"
    DIAL_CC = "dial-cc"
    DIAL_PRESS = "dial-press"


@dataclass(frozen=True)
class PadEvent:
    """One decoded, in-scope pad input."""

    kind: PadEventKind
    key_index: int | None = None


def decode_pad_event(message: Mapping[str, Any]) -> PadEvent | None:
    """Decode one vendor message into a pad event, or ``None`` if out of scope.

    Agent Keys act on key-down (``act == 1``) only; releases decode to
    nothing. Dial detents are momentary and have been physically observed
    with several ``act`` values, so rotation fires on any of them. The dial
    press follows key semantics. Everything else — action keys, joystick,
    replies — is ignored entirely.
    """
    if message.get("m") != EVENT_METHOD:
        return None
    params = message.get("p")
    if not isinstance(params, Mapping):
        return None
    key = params.get("k")
    if key == DIAL_CW_ID:
        return PadEvent(PadEventKind.DIAL_CW)
    if key == DIAL_CC_ID:
        return PadEvent(PadEventKind.DIAL_CC)
    if key == DIAL_PRESS_ID:
        return PadEvent(PadEventKind.DIAL_PRESS) if params.get("act") == 1 else None
    if key in AGENT_KEY_IDS and params.get("act") == 1:
        return PadEvent(PadEventKind.KEY_DOWN, key_index=AGENT_KEY_IDS.index(str(key)))
    return None


class PadDevice(Protocol):
    """The slice of a FreeMicro ``Device`` this adapter touches."""

    transport: str

    def send(self, message: dict[str, Any]) -> None: ...

    def self_test(self, timeout: float = ...) -> dict[str, Any] | None: ...

    def request_stop(self) -> None: ...


class FreeMicroSeam(Protocol):
    """The four FreeMicro callables the adapter is built on."""

    @property
    def run_with_reconnect(self) -> Callable[..., None]: ...

    @property
    def close_shared(self) -> Callable[[], None]: ...

    @property
    def thread_entry(self) -> Callable[..., dict[str, Any]]: ...

    @property
    def thstatus_message(self) -> Callable[..., dict[str, Any]]: ...


class MacDependencyError(RuntimeError):
    """FreeMicro is not importable; the message says how to fix it."""


@dataclass(frozen=True)
class _LoadedSeam:
    run_with_reconnect: Callable[..., None]
    close_shared: Callable[[], None]
    thread_entry: Callable[..., dict[str, Any]]
    thstatus_message: Callable[..., dict[str, Any]]


def load_freemicro_seam() -> FreeMicroSeam:
    """Import FreeMicro lazily and expose exactly the seams the adapter uses."""
    try:
        from freemicro import device as fm_device
        from freemicro.device import lighting as fm_lighting
    except ImportError as exc:
        raise MacDependencyError(
            "freemicro 0.5.0 is required to drive the Codex Micro; install "
            "the Mac extra: pip install 'ghost-deck[mac]'"
        ) from exc
    return _LoadedSeam(
        run_with_reconnect=fm_device.run_with_reconnect,
        close_shared=fm_device.close_shared,
        thread_entry=fm_lighting.thread_entry,
        thstatus_message=fm_lighting.thstatus_message,
    )


class ForbiddenPadWrite(RuntimeError):
    """A message that is not a pure Agent-Key status write was refused."""


def ensure_agent_key_write(message: object) -> None:
    """Fail closed unless ``message`` is exactly an Agent-Key status write.

    This runs on the final built message, immediately before the transport,
    so no code path — including a future bug in frame construction — can
    reach the pad with anything but ``v.oai.thstatus`` entries for ids 0-5
    carrying the minimal field set plus the mandatory explicit ``sk: 0`` /
    ``sa: 0`` refusal of vendor key/ambient synchronization.
    """
    if not isinstance(message, dict) or set(message) != {"m", "p"}:
        raise ForbiddenPadWrite("only bare v.oai.thstatus notifications may be sent")
    if message["m"] != STATUS_METHOD:
        raise ForbiddenPadWrite(f"method {message['m']!r} is forbidden; only {STATUS_METHOD}")
    entries = message["p"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= KEYS_PER_BANK:
        raise ForbiddenPadWrite("status write needs 1-6 Agent-Key entries")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ForbiddenPadWrite("status entry must be an object")
        if set(entry) - _ALLOWED_ENTRY_FIELDS:
            raise ForbiddenPadWrite("status entry carries unsupported fields")
        key_id = entry.get("id")
        if isinstance(key_id, bool) or not isinstance(key_id, int) or not 0 <= key_id < 6:
            raise ForbiddenPadWrite("status entry id must be an Agent-Key id 0-5")
        color = entry.get("c")
        if isinstance(color, bool) or not isinstance(color, int) or not 0 <= color <= 0xFFFFFF:
            raise ForbiddenPadWrite("status entry colour must be 0x000000-0xFFFFFF")
        if entry.get("e") not in _ALLOWED_EFFECT_IDS:
            raise ForbiddenPadWrite("status entry effect must be solid or shallow-breath")
        for field in ("b", "s"):
            value = entry.get(field)
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ForbiddenPadWrite(f"status entry {field!r} must be a number")
            if not 0.0 <= float(value) <= 1.0:
                raise ForbiddenPadWrite(f"status entry {field!r} must be within 0-1")
        for field in _SYNC_FIELDS:
            sync = entry.get(field)
            if isinstance(sync, bool) or not isinstance(sync, int) or sync != 0:
                raise ForbiddenPadWrite(
                    f"status entry {field!r} must be the integer 0: vendor "
                    "key/ambient sync is explicitly refused on every write"
                )


def sanitize_status_index(value: object) -> int | str:
    """A firmware index (``profile_index``/``layer_index``) safe for logs.

    Only a plain non-bool integer is echoed; anything else — missing field,
    wrong type, nested vendor structure — collapses to ``"unknown"`` so a
    raw ``device.status`` payload can never leak into the log line.
    """
    return value if isinstance(value, int) and not isinstance(value, bool) else "unknown"


def frame_signature(frames: Sequence[LedFrame]) -> str:
    """A concise, privacy-safe signature of one six-key board frame.

    Status colours, effects and brightness only — never sessions, paths or
    identifiers — so a live terminal can prove that a device write actually
    returned (as opposed to a renderer merely requesting one).
    """
    return " ".join(
        f"#{frame.color:06X}/{frame.effect.value}/b{frame.brightness:.2f}" for frame in frames
    )


class AgentKeyWriter:
    """The one guarded write path from frames to the pad."""

    def __init__(self, seam: FreeMicroSeam) -> None:
        self._seam = seam
        self._device: PadDevice | None = None

    @property
    def attached(self) -> bool:
        return self._device is not None

    def attach(self, device: PadDevice) -> None:
        self._device = device

    def detach(self) -> None:
        self._device = None

    def paint(self, frames: Sequence[LedFrame]) -> None:
        """Send one complete six-key status write built by FreeMicro.

        Every entry explicitly refuses vendor sync (``sync_keys=False``,
        ``sync_ambient=False`` → ``sk: 0`` / ``sa: 0`` on the wire): stale
        firmware sync state from any earlier writer must never flatten the
        six individual statuses. One INFO signature line is logged only
        after the transport call returns, so live terminal output
        distinguishes a completed device write from a mere render request.
        """
        device = self._device
        if device is None:
            raise ForbiddenPadWrite("no pad attached")
        if len(frames) != KEYS_PER_BANK:
            raise ForbiddenPadWrite(f"a board frame is exactly {KEYS_PER_BANK} keys")
        entries = [
            self._seam.thread_entry(
                index,
                frame.color,
                frame.effect.value,
                frame.brightness,
                frame.speed,
                sync_keys=False,
                sync_ambient=False,
            )
            for index, frame in enumerate(frames)
        ]
        message = self._seam.thstatus_message(entries)
        ensure_agent_key_write(message)
        device.send(message)
        _LOG.info("device write returned: %s", frame_signature(frames))


class _ShutdownRequested(Exception):
    """Raised inside the pad thread to unwind while the handle is still open."""


class CodexMicroPad:
    """Owns the dedicated hardware thread and the latest-frame handoff."""

    def __init__(
        self,
        seam: FreeMicroSeam,
        *,
        tick_interval: float = DEFAULT_TICK_INTERVAL,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
        self_test_timeout: float = DEFAULT_SELF_TEST_TIMEOUT,
    ) -> None:
        self._seam = seam
        self._writer = AgentKeyWriter(seam)
        self._tick_interval = tick_interval
        self._retry_interval = retry_interval
        self._self_test_timeout = self_test_timeout
        self._lock = threading.Lock()
        self._latest: tuple[LedFrame, ...] | None = None
        self._painted: tuple[LedFrame, ...] | None = None
        self._device: PadDevice | None = None
        #: A device this adapter has ejected (failed ``device.status`` proof
        #: or a failed write) whose connection must be closed and reopened.
        #: FreeMicro 0.5.0's ``Device.stream()`` resets its stop flag at
        #: stream *entry*, erasing any ``request_stop()`` issued during
        #: ``on_connect`` — so the request is re-issued from ``on_tick``,
        #: which only runs once the stream is actually pumping.
        self._ejected: PadDevice | None = None
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_event: Callable[[PadEvent], None] = lambda event: None
        self._on_link: Callable[[bool], None] = lambda up: None
        self._on_exit: Callable[[], None] = lambda: None
        #: Whether the shutdown restore-to-white actually reached the pad.
        self.cleanup_restored: bool | None = None

    # -- asyncio-side surface ------------------------------------------------

    def start(
        self,
        *,
        on_event: Callable[[PadEvent], None],
        on_link: Callable[[bool], None],
        on_exit: Callable[[], None],
    ) -> None:
        """Start the hardware thread. Callbacks run *on that thread*."""
        if self._thread is not None:
            raise RuntimeError("hardware thread already started")
        self._on_event = on_event
        self._on_link = on_link
        self._on_exit = on_exit
        self._thread = threading.Thread(target=self._run, name="ghost-deck-pad", daemon=True)
        self._thread.start()

    def show(self, frames: tuple[LedFrame, ...]) -> None:
        """Overwrite the latest-frame slot; the pad thread paints on its tick."""
        if len(frames) != KEYS_PER_BANK:
            raise ValueError(f"a board frame is exactly {KEYS_PER_BANK} keys")
        with self._lock:
            self._latest = frames

    def stop(self, timeout: float = 5.0) -> bool:
        """Ask the thread to clean up and exit; join with a bounded wait."""
        self._stop_requested.set()
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        if thread.is_alive():
            _LOG.error("hardware thread did not stop within %.1fs", timeout)
            return False
        return True

    # -- pad-thread internals --------------------------------------------------

    def _run(self) -> None:
        try:
            self._seam.run_with_reconnect(
                self._handle_message,
                on_tick=self._tick,
                on_connect=self._handle_connect,
                on_disconnect=self._handle_disconnect,
                tick_interval=self._tick_interval,
                retry_interval=self._retry_interval,
            )
        except _ShutdownRequested:
            pass
        except Exception:
            _LOG.exception("hardware loop failed")
        finally:
            self._cleanup()
            try:
                self._seam.close_shared()
            except Exception:
                _LOG.exception("closing the pad handle failed")
            try:
                self._on_exit()
            except Exception:
                _LOG.exception("hardware exit callback failed")

    def _eject(self, device: PadDevice) -> None:
        """Force this connection closed so the seam reopens it.

        The writer stays detached and the device is remembered as ejected:
        the immediate ``request_stop()`` covers a stream that is already
        pumping, and :meth:`_tick` re-issues it in case FreeMicro's
        ``Device.stream()`` has yet to run (its entry resets the stop flag,
        which would otherwise erase this request forever).
        """
        self._writer.detach()
        self._device = None
        self._ejected = device
        device.request_stop()

    def _handle_connect(self, device: PadDevice) -> None:
        """Require ``device.status`` proof, then attach and repaint."""
        try:
            status = device.self_test(self._self_test_timeout)
        except Exception:
            _LOG.exception("device.status round trip raised")
            status = None
        if status is None:
            _LOG.warning("device.status round trip failed; refusing LED writes and reconnecting")
            self._eject(device)
            self._notify_link(False)
            return
        # The sanitized indices prove the pad's live profile/layer setting in
        # the terminal (e.g. whether Layer 2 is active) without dumping the
        # raw device.status payload.
        _LOG.info(
            "pad connected over %s; device.status OK (profile_index=%s, layer_index=%s)",
            device.transport,
            sanitize_status_index(status.get("profile_index")),
            sanitize_status_index(status.get("layer_index")),
        )
        self._ejected = None
        self._device = device
        self._writer.attach(device)
        self._painted = None  # force a repaint of the current frame
        self._repaint_if_needed()
        if self._writer.attached:  # the connect repaint may itself have ejected
            self._notify_link(True)

    def _handle_disconnect(self) -> None:
        _LOG.warning("pad disconnected; waiting to reconnect")
        self._writer.detach()
        self._device = None
        self._ejected = None
        self._painted = None
        self._notify_link(False)

    def _handle_message(self, message: dict[str, Any]) -> None:
        try:
            event = decode_pad_event(message)
            if event is not None:
                self._on_event(event)
        except Exception:
            # A bad handler must never kill the IOKit loop.
            _LOG.exception("pad event handler failed")

    def _tick(self) -> None:
        if self._stop_requested.is_set():
            # Unwind through the seam's stream while the handle is still
            # open, so cleanup can restore white before the close.
            raise _ShutdownRequested
        ejected = self._ejected
        if ejected is not None:
            # A tick proves the stream is pumping, i.e. Device.stream() has
            # already reset its stop flag at entry. Re-request the stop now
            # (idempotent) so run_with_reconnect closes and reopens.
            ejected.request_stop()
            return
        self._repaint_if_needed()

    def _repaint_if_needed(self) -> None:
        """Paint the latest frame once, only when it changed.

        Never repaints an unchanged frame: a redundant write would restart
        breathing effects. Write failures force a reconnect through the seam
        rather than killing the thread.
        """
        if not self._writer.attached:
            return
        with self._lock:
            latest = self._latest
        if latest is None or latest == self._painted:
            return
        try:
            self._writer.paint(latest)
        except _ShutdownRequested:
            raise
        except Exception:
            _LOG.exception("pad write failed; forcing reconnect")
            device = self._device
            if device is not None:
                self._eject(device)
            return
        self._painted = latest

    def _notify_link(self, up: bool) -> None:
        try:
            self._on_link(up)
        except Exception:
            _LOG.exception("pad link callback failed")

    def _cleanup(self) -> None:
        """Restore factory white if the pad is reachable; report honestly."""
        if not self._writer.attached:
            _LOG.warning("pad unreachable at shutdown; Agent Keys were not restored")
            self.cleanup_restored = False
            return
        try:
            self._writer.paint((FACTORY_WHITE_FRAME,) * KEYS_PER_BANK)
        except Exception as exc:
            _LOG.warning("could not restore Agent Keys to white at shutdown: %s", exc)
            self.cleanup_restored = False
            return
        _LOG.info("all six Agent Keys restored to factory white")
        self.cleanup_restored = True
