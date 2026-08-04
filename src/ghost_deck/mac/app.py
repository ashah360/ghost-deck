"""Mac client orchestration: feed → board → hardware, plus key/dial actions.

:class:`MacDeckClient` is the single place where the pieces meet. It owns the
authoritative render inputs — the latest snapshot, the feed link state, and
the client-local bank — and every change to any of them recomputes the six
frames through the pure renderer and hands them to the hardware port's
latest-frame slot. Pad events arrive from the hardware thread through a
bounded handoff (a small overwrite-oldest buffer plus one scheduled drain)
so the asyncio side can never accumulate an unbounded event queue.

Action policy, deliberately narrow:

- An occupied Agent-Key press navigates to that slot's Cursor session via
  the verified deep link; if the slot is terminal and unread, an idempotent
  acknowledgement is enqueued after a successful navigation.
- An empty key, a slot without a navigable ``bc-`` session id, and any press
  while the feed is not live (unresolved bootstrap or explicit down) are
  logged no-ops. No visual press cue is emitted: the six frames always
  remain a pure function of authoritative state.
- The dial only changes banks: CW/CC step with wraparound among existing
  banks, press returns to bank 0. Nothing switches banks automatically.
- There are no stop/delete/approve/merge mutations of any kind.

Logs carry revisions, banks, statuses, and slot numbers — never the bearer
token, prompts, repo paths, or raw snapshot payloads.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import Protocol

import aiohttp

from ..domain import is_terminal
from ..snapshot import Snapshot
from .actions import AckSender, CursorNavigator, is_valid_bcid
from .bankstate import BankStore
from .board import (
    FACTORY_WHITE_FRAME,
    KEYS_PER_BANK,
    LedFrame,
    bank_count,
    bank_label,
    bank_slot,
    clamp_bank,
    render_board,
    slot_view_at,
)
from .feed import DEFAULT_STALE_AFTER, SnapshotFeed, make_client_session
from .hardware import CodexMicroPad, FreeMicroSeam, PadEvent, PadEventKind
from .health import ClientState, HealthPublisher
from .tunnel import SshTunnel

_LOG = logging.getLogger("ghost_deck.mac.app")

#: Pad events a human can produce vastly outrun this only if something is
#: wrong; older events are dropped first, which is the right failure mode
#: for momentary inputs.
_PAD_EVENT_BUFFER = 32

#: How long shutdown waits for the tunnel supervisor task after asking it to
#: stop; only reached when the stop stage itself failed, in which case the
#: task is cancelled and reaps its child through its own finally.
_TUNNEL_JOIN_GRACE = 10.0


class _FeedState(Enum):
    """The feed link as the renderer must see it, bootstrap included.

    Until the feed has produced either a valid snapshot or an explicit
    failure, the link is *unresolved*: the pad keeps its factory-like solid
    white rather than claiming a link-down that has not actually happened.
    Every explicit feed result — down/stale/auth/protocol failures included —
    resolves the state permanently to LIVE or DOWN.
    """

    UNRESOLVED = auto()
    LIVE = auto()
    DOWN = auto()


class HardwarePort(Protocol):
    """What the orchestrator needs from a pad: frames in, events out."""

    def start(
        self,
        *,
        on_event: Callable[[PadEvent], None],
        on_link: Callable[[bool], None],
        on_exit: Callable[[], None],
    ) -> None: ...

    def show(self, frames: tuple[LedFrame, ...]) -> None: ...

    def stop(self, timeout: float = ...) -> bool: ...


class MacDeckClient:
    """One running Mac client. Construct, then ``await run()``."""

    def __init__(
        self,
        *,
        server_url: str,
        token: str,
        session: aiohttp.ClientSession,
        hardware: HardwarePort,
        bank_store: BankStore,
        navigator: CursorNavigator | None = None,
        stale_after: float = DEFAULT_STALE_AFTER,
        health: HealthPublisher | None = None,
        tunnel: SshTunnel | None = None,
    ) -> None:
        self._session = session
        self._hardware = hardware
        self._bank_store = bank_store
        self._health = health
        self._tunnel = tunnel
        self._navigator = navigator if navigator is not None else CursorNavigator()
        self._feed = SnapshotFeed(server_url, token, self, stale_after=stale_after)
        self._acks = AckSender(server_url, token, session)
        self._snapshot: Snapshot | None = None
        self._feed_state = _FeedState.UNRESOLVED
        self._bank = bank_store.load()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = asyncio.Event()
        self._stopping = False
        self._exit_code = 0
        self._pad_lock = threading.Lock()
        self._pad_events: deque[PadEvent] = deque(maxlen=_PAD_EVENT_BUFFER)
        self._pad_drain_scheduled = False
        self._action_tasks: set[asyncio.Task[None]] = set()

    # -- lifecycle -------------------------------------------------------------

    async def run(self) -> int:
        """Run until :meth:`request_stop`; always unwinds in order.

        One lifecycle boundary covers startup, runtime, and shutdown: an
        exception anywhere — the first repaint, the hardware thread start,
        any cleanup stage — records one safe named error, forces a nonzero
        exit, and still attempts every remaining cleanup stage, ending with
        the terminal health write. No failure may leave the health file
        claiming ``running``, a tunnel child alive, or a task behind.
        """
        self._loop = asyncio.get_running_loop()
        _LOG.info("starting on bank %d (%s)", self._bank, bank_label(self._bank))
        heartbeat_task: asyncio.Task[None] | None = None
        tunnel_task: asyncio.Task[None] | None = None
        feed_task: asyncio.Task[None] | None = None
        hardware_started = False
        hardware_stopped = True
        try:
            if self._health is not None:
                self._health.set_bank(self._bank, bank_label(self._bank))
                self._health.set_client(ClientState.RUNNING)
            self._repaint()  # factory white until the feed resolves either way
            self._hardware.start(
                on_event=self._pad_event_from_thread,
                on_link=self._pad_link_from_thread,
                on_exit=self._pad_exit_from_thread,
            )
            hardware_started = True
            if self._health is not None:
                heartbeat_task = asyncio.create_task(self._health.run(), name="deck-mac-health")
            if self._tunnel is not None:
                tunnel_task = asyncio.create_task(self._tunnel.run(), name="deck-mac-tunnel")
                tunnel_task.add_done_callback(self._tunnel_task_finished)
            feed_task = asyncio.create_task(self._feed.run(self._session), name="deck-mac-feed")
            feed_task.add_done_callback(self._feed_task_finished)
            await self._stop.wait()
        except Exception as exc:
            _LOG.exception("mac client failed")
            self._record_failure(f"client-failed ({type(exc).__name__})")
        finally:
            # Order matters. First reject all new pad work (``_stopping``
            # gates the pad callbacks and the drain), then stop and join the
            # event *source* — the hardware thread — and only then drain the
            # sinks. No event arriving during shutdown may start a navigation
            # or an acknowledgement. The feed is cancelled early; that is
            # safe because it only ever repaints. The tunnel child is
            # terminated and reaped after the feed stops needing it, and the
            # health heartbeat is cancelled last so the terminal document
            # below is the file's final content. Every stage is individually
            # guarded: one failing stage is recorded and never skips the rest.
            self._stopping = True
            if feed_task is not None:
                feed_task.cancel()
            if hardware_started:
                try:
                    hardware_stopped = await asyncio.to_thread(self._hardware.stop)
                except Exception:
                    _LOG.exception("stopping the hardware thread raised")
                    self._record_failure("shutdown-hardware-stop-failed")
                    hardware_stopped = False
            if feed_task is not None:
                await asyncio.gather(feed_task, return_exceptions=True)
            for task in list(self._action_tasks):
                task.cancel()
            if self._action_tasks:
                await asyncio.gather(*self._action_tasks, return_exceptions=True)
            await self._guarded_stage("ack-close", self._acks.aclose)
            if self._tunnel is not None:
                await self._guarded_stage("tunnel-stop", self._tunnel.stop)
            if tunnel_task is not None:
                # A healthy stop already left the supervisor terminal; the
                # bound only matters when tunnel-stop itself failed, in
                # which case cancellation still reaps through run's finally.
                try:
                    async with asyncio.timeout(_TUNNEL_JOIN_GRACE):
                        await asyncio.gather(tunnel_task, return_exceptions=True)
                except TimeoutError:
                    tunnel_task.cancel()
                    await asyncio.gather(tunnel_task, return_exceptions=True)
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
        if not hardware_stopped:
            # Cleanup-to-white is best effort and reported separately; a
            # thread that failed to *stop* is a real failure and must not
            # masquerade as a clean exit.
            _LOG.error("hardware thread failed to stop; exiting with failure")
            self._exit_code = self._exit_code or 1
        if self._health is not None:
            try:
                self._health.publish_stopped(exit_code=self._exit_code)
            except Exception:
                _LOG.exception("the terminal health write failed")
        if self._exit_code == 0:
            _LOG.info("shutdown complete")
        return self._exit_code

    def _record_failure(self, message: str) -> None:
        """Force a nonzero exit and best-effort record one safe named error."""
        self._exit_code = self._exit_code or 1
        if self._health is not None:
            try:
                self._health.set_error(message)
            except Exception:
                _LOG.exception("recording %r in the health file failed", message)

    async def _guarded_stage(self, name: str, action: Callable[[], Awaitable[None]]) -> None:
        """One shutdown stage; a failure is recorded and never skips the rest."""
        try:
            await action()
        except Exception:
            _LOG.exception("shutdown stage %s failed", name)
            self._record_failure(f"shutdown-{name}-failed")

    def request_stop(self, *, exit_code: int = 0) -> None:
        if not self._stop.is_set():
            self._exit_code = exit_code
            self._stop.set()

    def _feed_task_finished(self, task: asyncio.Task[None]) -> None:
        if self._stopping or task.cancelled():
            return
        # The feed loops forever by design; ending any other way is a bug
        # that must be visible, not a silently frozen board.
        _LOG.error("snapshot feed ended unexpectedly", exc_info=task.exception())
        if self._health is not None:
            self._health.set_error("feed-ended-unexpectedly")
        self.request_stop(exit_code=1)

    def _tunnel_task_finished(self, task: asyncio.Task[None]) -> None:
        if self._stopping or task.cancelled():
            return
        # The tunnel supervisor loops until told to stop; any other ending
        # means nothing will ever respawn ssh again — fail visibly.
        _LOG.error("ssh tunnel supervisor ended unexpectedly", exc_info=task.exception())
        if self._health is not None:
            self._health.set_error("tunnel-supervisor-ended")
        self.request_stop(exit_code=1)

    # -- feed listener (event-loop thread) --------------------------------------

    def feed_snapshot(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        self._feed_state = _FeedState.LIVE
        if self._health is not None:
            self._health.set_feed_up(snapshot.revision)
        clamped = clamp_bank(self._bank, snapshot)
        if clamped != self._bank:
            _LOG.info(
                "bank %d no longer exists; clamped to %d (%s)",
                self._bank,
                clamped,
                bank_label(clamped),
            )
            self._set_bank(clamped)
        self._repaint()

    def feed_down(self, reason: str) -> None:
        self._feed_state = _FeedState.DOWN
        if self._health is not None:
            self._health.set_feed_down(reason)
        self._repaint()

    # -- pad callbacks (hardware thread) -----------------------------------------

    def _pad_event_from_thread(self, event: PadEvent) -> None:
        if self._stopping:
            return  # shutdown has begun; no new pad work is accepted
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._pad_lock:
            self._pad_events.append(event)
            if self._pad_drain_scheduled:
                return
            self._pad_drain_scheduled = True
        loop.call_soon_threadsafe(self._drain_pad_events)

    def _pad_link_from_thread(self, up: bool) -> None:
        # The hardware adapter already repaints on reconnect; the transition
        # only needs to reach the health file, via the event loop.
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._pad_link_changed, up)

    def _pad_link_changed(self, up: bool) -> None:
        if self._health is not None and not self._stopping:
            self._health.set_pad(up)

    def _pad_exit_from_thread(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._stopping:
            return
        loop.call_soon_threadsafe(self._hardware_died)

    def _hardware_died(self) -> None:
        if self._stopping:
            return
        _LOG.error("hardware thread exited unexpectedly")
        if self._health is not None:
            self._health.set_error("hardware-thread-exited")
        self.request_stop(exit_code=1)

    # -- event handling (event-loop thread) ---------------------------------------

    def _drain_pad_events(self) -> None:
        with self._pad_lock:
            events = list(self._pad_events)
            self._pad_events.clear()
            self._pad_drain_scheduled = False
        if self._stopping:
            return  # events already queued when shutdown began are discarded
        for event in events:
            self._handle_pad_event(event)

    def _handle_pad_event(self, event: PadEvent) -> None:
        if self._stopping:
            return
        if event.kind is PadEventKind.DIAL_CW:
            self._step_bank(1)
        elif event.kind is PadEventKind.DIAL_CC:
            self._step_bank(-1)
        elif event.kind is PadEventKind.DIAL_PRESS:
            if self._bank != 0:
                self._set_bank(0)
                self._repaint()
        elif event.kind is PadEventKind.KEY_DOWN and event.key_index is not None:
            self._handle_key_down(event.key_index)

    def _step_bank(self, delta: int) -> None:
        count = bank_count(self._snapshot)
        target = (self._bank + delta) % count
        if target != self._bank:
            self._set_bank(target)
            self._repaint()

    def _set_bank(self, bank: int) -> None:
        self._bank = bank
        self._bank_store.save(bank)
        if self._health is not None:
            self._health.set_bank(bank, bank_label(bank))
        _LOG.info("bank %d (%s)", bank, bank_label(bank))

    def _handle_key_down(self, key_index: int) -> None:
        if self._feed_state is not _FeedState.LIVE:
            _LOG.info("Agent Key %d pressed while the feed is not live; no action", key_index)
            return
        slot = bank_slot(self._bank, key_index)
        view = slot_view_at(self._snapshot, slot)
        if view is None:
            _LOG.debug("Agent Key %d (slot %d) is empty; no action", key_index, slot)
            return
        bcid = view.cursor_session_id
        if not is_valid_bcid(bcid):
            _LOG.warning(
                "slot %d (status=%s) has no navigable Cursor session id; no action",
                slot,
                view.status.value,
            )
            return
        assert bcid is not None
        _LOG.info(
            "navigating: slot=%d status=%s unread=%s",
            slot,
            view.status.value,
            view.unread,
        )
        task = asyncio.get_running_loop().create_task(
            self._navigate_and_ack(bcid, view.uid, ack=view.unread and is_terminal(view.status)),
            name=f"deck-navigate-slot-{slot}",
        )
        self._action_tasks.add(task)
        task.add_done_callback(self._action_tasks.discard)

    async def _navigate_and_ack(self, bcid: str, uid: str, *, ack: bool) -> None:
        opened = await self._navigator.open_session(bcid)
        if opened and ack:
            self._acks.enqueue(uid)

    # -- rendering ---------------------------------------------------------------

    def _repaint(self) -> None:
        if self._feed_state is _FeedState.UNRESOLVED:
            # Before Ghost Deck has proven or explicitly failed the feed,
            # the six Agent Keys keep their factory-like solid white.
            self._hardware.show((FACTORY_WHITE_FRAME,) * KEYS_PER_BANK)
            return
        self._hardware.show(
            render_board(self._snapshot, self._bank, self._feed_state is _FeedState.LIVE)
        )


async def run_mac_until_signal(
    *,
    server_url: str,
    token: str,
    seam: FreeMicroSeam,
    bank_store: BankStore,
    stale_after: float,
    health: HealthPublisher | None = None,
    tunnel: SshTunnel | None = None,
) -> int:
    """Assemble the real client and run it until SIGINT/SIGTERM."""
    loop = asyncio.get_running_loop()
    session = make_client_session()
    hardware = CodexMicroPad(seam)
    client = MacDeckClient(
        server_url=server_url,
        token=token,
        session=session,
        hardware=hardware,
        bank_store=bank_store,
        stale_after=stale_after,
        health=health,
        tunnel=tunnel,
    )
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, client.request_stop)
    try:
        return await client.run()
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)
        await session.close()
