"""Independent menu-bar watchdog over the controller's health file.

The controller process can die with the LEDs frozen on their last frames, so
liveness must be judged by a *separate* process. ``ghost-deck mac-menubar``
is that process: it polls the health file once per second and shows a
compact status-item title that never relies on colour alone —

- ``GD ✓`` — controller heartbeat fresh, feed up, pad up, tunnel up (or
  intentionally disabled).
- ``GD !`` — controller alive but degraded: feed, pad, or tunnel down.
- ``GD ×`` — dead: no health file, unreadable/unsupported document, a
  ``stopped``/``failed`` controller, or a heartbeat outside the freshness
  window in either direction (a materially future timestamp is as dead as a
  stale one). Missing and malformed are never optimistic.

The menu itself carries the read-only detail rows (controller, feed, pad,
tunnel, bank, revision, update age, last safe error) and exactly one action:
quitting the menu bar. There are deliberately no stop/restart/ack controls —
the watchdog observes, it never drives.

Everything that decides *what* to display is a pure function over the file's
bytes and a clock, so the whole vocabulary is unit-testable on Linux. The
Cocoa shell is a thin seam over `rumps <https://github.com/jaredks/rumps>`_
(BSD-3-Clause), imported lazily and only on macOS; tests drive a fake
implementation of the same seam. Raw file content is never logged — a
malformed document is reported as dead, not echoed anywhere.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from .health import HEALTH_VERSION, ClientState, LinkState, MacHealth, TunnelHealth

#: How often the watchdog re-reads the health file.
POLL_INTERVAL = 1.0
#: A heartbeat older than this is a dead controller. The controller writes
#: at least once per second, so 8 seconds is many missed beats.
STALE_AFTER = 8.0
#: A health document is a few hundred bytes; anything near this cap is not
#: a health document. The bounded read keeps a hostile or corrupt file from
#: ballooning the watchdog.
MAX_HEALTH_BYTES = 64 * 1024

TITLE_HEALTHY = "GD ✓"
TITLE_DEGRADED = "GD !"
TITLE_DEAD = "GD ×"

APP_NAME = "Ghost Deck"
QUIT_LABEL = "Quit Menu Bar"


@dataclass(frozen=True)
class MenuModel:
    """Everything the status item displays: one title, fixed detail rows."""

    title: str
    rows: tuple[str, ...]


def read_health_document(path: Path) -> bytes | None:
    """The file's bytes, or ``None`` for missing/unreadable/oversized."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_HEALTH_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_HEALTH_BYTES:
        return None
    return data


def parse_health(raw: bytes | None) -> MacHealth | None:
    """A validated, supported health document — or ``None``, never a guess."""
    if raw is None:
        return None
    try:
        health = MacHealth.model_validate_json(raw)
    except (ValidationError, ValueError):
        return None
    if health.health_version != HEALTH_VERSION:
        return None
    return health


def _is_stale(health: MacHealth, now: float, stale_after: float) -> bool:
    """A heartbeat outside the freshness window, in either direction.

    A timestamp materially in the *future* is as dead as a stale one — a
    forged or clock-broken document must never read as fresh forever.
    """
    return abs(now - health.updated_at) > stale_after


def _title_for(health: MacHealth, now: float, stale_after: float) -> str:
    if health.client is not ClientState.RUNNING:
        return TITLE_DEAD
    if _is_stale(health, now, stale_after):
        return TITLE_DEAD
    if (
        health.feed is not LinkState.UP
        or health.pad is not LinkState.UP
        or health.tunnel not in (TunnelHealth.UP, TunnelHealth.DISABLED)
    ):
        return TITLE_DEGRADED
    return TITLE_HEALTHY


def menu_model(
    health: MacHealth | None,
    now: float,
    *,
    stale_after: float = STALE_AFTER,
) -> MenuModel:
    """The complete display decision. Pure: (document, clock) → model."""
    if health is None:
        return MenuModel(
            title=TITLE_DEAD,
            rows=(
                "controller: no readable health file",
                "feed: —",
                "pad: —",
                "tunnel: —",
                "bank: —",
                "revision: —",
                "updated: —",
                "error: —",
            ),
        )
    delta = now - health.updated_at
    age = max(0.0, delta)
    if health.client is ClientState.RUNNING and _is_stale(health, now, stale_after):
        if delta >= 0:
            controller = f"controller: stale (no heartbeat for {age:.0f}s, pid {health.pid})"
        else:
            controller = (
                f"controller: stale (heartbeat {-delta:.0f}s in the future, pid {health.pid})"
            )
    else:
        controller = f"controller: {health.client.value} (pid {health.pid})"
    feed = f"feed: {health.feed.value}"
    if health.feed is LinkState.DOWN and health.feed_reason is not None:
        feed = f"feed: down ({health.feed_reason})"
    return MenuModel(
        title=_title_for(health, now, stale_after),
        rows=(
            controller,
            feed,
            f"pad: {health.pad.value}",
            f"tunnel: {health.tunnel.value}",
            f"bank: {health.bank_label}",
            f"revision: {health.revision if health.revision is not None else '—'}",
            f"updated: {age:.0f}s ago",
            f"error: {health.last_error if health.last_error is not None else '—'}",
        ),
    )


class MenuBarUI(Protocol):
    """The thin shell the watchdog drives; rumps behind it, a fake in tests."""

    def set_title(self, title: str) -> None: ...

    def set_rows(self, rows: Sequence[str]) -> None: ...

    def run(self, tick: Callable[[], None], interval: float) -> int: ...


class MenuBarDependencyError(RuntimeError):
    """rumps is not importable; the message says how to fix it."""


class RumpsUI:
    """The real Cocoa shell: one rumps app, fixed read-only menu rows.

    rumps ships no type information; it crosses this seam as ``Any`` and
    everything decision-shaped stays in the pure functions above.
    """

    def __init__(self, rumps_module: Any) -> None:
        self._rumps = rumps_module
        self._app = rumps_module.App(APP_NAME, title=TITLE_DEAD, quit_button=QUIT_LABEL)
        self._items: list[Any] = []

    def set_title(self, title: str) -> None:
        self._app.title = title

    def set_rows(self, rows: Sequence[str]) -> None:
        if not self._items:
            for text in rows:
                item = self._rumps.MenuItem(text)
                self._items.append(item)
                self._app.menu.add(item)
            return
        for item, text in zip(self._items, rows, strict=True):
            item.title = text

    def run(self, tick: Callable[[], None], interval: float) -> int:
        timer = self._rumps.Timer(lambda _timer: tick(), interval)
        timer.start()
        self._app.run()
        return 0


def load_rumps_ui() -> MenuBarUI:
    """Import rumps lazily and build the real shell. macOS only."""
    try:
        import rumps
    except ImportError as exc:
        raise MenuBarDependencyError(
            "rumps is required for the menu-bar watchdog; install the Mac "
            "extra: pip install 'ghost-deck[mac]'"
        ) from exc
    return RumpsUI(rumps)


def run_menubar(
    ui: MenuBarUI,
    health_path: Path,
    *,
    poll_interval: float = POLL_INTERVAL,
    stale_after: float = STALE_AFTER,
    clock: Callable[[], float] = time.time,
) -> int:
    """Poll the health file and keep the status item honest until quit."""

    def tick() -> None:
        model = menu_model(
            parse_health(read_health_document(health_path)),
            clock(),
            stale_after=stale_after,
        )
        ui.set_title(model.title)
        ui.set_rows(model.rows)

    tick()  # never present an optimistic default before the first poll
    return ui.run(tick, poll_interval)
