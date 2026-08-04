"""Menu-bar watchdog: pure display decisions, fake-UI lifecycle, CLI guard."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_health import make_health

from ghost_deck.cli import main
from ghost_deck.mac.health import ClientState, HealthWriter, LinkState, TunnelHealth
from ghost_deck.mac.menubar import (
    MAX_HEALTH_BYTES,
    STALE_AFTER,
    TITLE_DEAD,
    TITLE_DEGRADED,
    TITLE_HEALTHY,
    MenuModel,
    RumpsUI,
    menu_model,
    parse_health,
    read_health_document,
    run_menubar,
)

NOW = 1_785_000_000.0


def model(**overrides: object) -> MenuModel:
    return menu_model(make_health(**overrides), NOW)


# -- reading and parsing: never optimistic ---------------------------------------------


def test_missing_file_reads_as_none(tmp_path: Path) -> None:
    assert read_health_document(tmp_path / "absent.json") is None


def test_unreadable_file_reads_as_none(tmp_path: Path) -> None:
    directory = tmp_path / "health.json"
    directory.mkdir()  # a directory cannot be read as a file
    assert read_health_document(directory) is None


def test_oversized_file_reads_as_none(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    path.write_bytes(b"x" * (MAX_HEALTH_BYTES + 1))
    assert read_health_document(path) is None


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"{}",
        b'{"health_version": 1}',  # missing fields
        b"[1, 2, 3]",
        b'{"health_version": 1, "pid": "x"}',
    ],
)
def test_malformed_documents_parse_as_none(raw: bytes) -> None:
    assert parse_health(raw) is None


def test_unsupported_health_version_parses_as_none() -> None:
    raw = make_health().model_copy(update={"health_version": 2}).model_dump_json()
    assert parse_health(raw.encode("utf-8")) is None


def test_documents_with_extra_fields_parse_as_none() -> None:
    # The schema is exact in both directions (extra='forbid'): a document
    # carrying anything beyond the contract is not this contract.
    import json

    document = json.loads(make_health().model_dump_json())
    document["token"] = "smuggled"
    assert parse_health(json.dumps(document).encode("utf-8")) is None


@pytest.mark.parametrize("timestamp", ["NaN", "Infinity", "-Infinity", "-1"])
def test_non_finite_or_negative_timestamps_parse_as_none(timestamp: str) -> None:
    import json

    document = json.loads(make_health().model_dump_json())
    document["updated_at"] = json.loads(timestamp)
    raw = json.dumps(document, allow_nan=True).encode("utf-8")
    assert parse_health(raw) is None


def test_valid_document_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    HealthWriter(path).write(make_health())
    assert parse_health(read_health_document(path)) == make_health()


# -- title decisions -------------------------------------------------------------------


def test_missing_health_is_dead_never_optimistic() -> None:
    result = menu_model(None, NOW)
    assert result.title == TITLE_DEAD
    assert result.rows[0] == "controller: no readable health file"
    assert len(result.rows) == 8


def test_healthy_when_everything_is_up() -> None:
    assert model(updated_at=NOW - 1.0).title == TITLE_HEALTHY


def test_tunnel_disabled_is_still_healthy() -> None:
    assert model(tunnel=TunnelHealth.DISABLED).title == TITLE_HEALTHY


@pytest.mark.parametrize("state", [ClientState.STOPPED, ClientState.FAILED])
def test_stopped_or_failed_controller_is_dead(state: ClientState) -> None:
    assert model(client=state).title == TITLE_DEAD


def test_starting_controller_is_dead_until_it_reports_running() -> None:
    assert model(client=ClientState.STARTING).title == TITLE_DEAD


def test_stale_heartbeat_is_dead() -> None:
    result = model(updated_at=NOW - STALE_AFTER - 1.0)
    assert result.title == TITLE_DEAD
    assert result.rows[0] == "controller: stale (no heartbeat for 9s, pid 4242)"


def test_heartbeat_at_the_threshold_is_still_alive() -> None:
    assert model(updated_at=NOW - STALE_AFTER).title == TITLE_HEALTHY


def test_materially_future_heartbeat_is_dead_not_fresh_forever() -> None:
    result = model(updated_at=NOW + STALE_AFTER + 3600.0)
    assert result.title == TITLE_DEAD
    assert result.rows[0] == "controller: stale (heartbeat 3608s in the future, pid 4242)"


def test_slightly_future_heartbeat_within_the_window_is_alive() -> None:
    # Sub-threshold skew (atomic write vs. clock read jitter) stays healthy.
    assert model(updated_at=NOW + STALE_AFTER - 1.0).title == TITLE_HEALTHY


def test_feed_down_is_degraded_with_reason() -> None:
    result = model(feed=LinkState.DOWN, feed_reason="stale")
    assert result.title == TITLE_DEGRADED
    assert "feed: down (stale)" in result.rows


def test_pad_down_is_degraded() -> None:
    assert model(pad=LinkState.DOWN).title == TITLE_DEGRADED


@pytest.mark.parametrize("state", [TunnelHealth.STARTING, TunnelHealth.DOWN, TunnelHealth.STOPPED])
def test_tunnel_not_up_is_degraded(state: TunnelHealth) -> None:
    assert model(tunnel=state).title == TITLE_DEGRADED


# -- menu rows -------------------------------------------------------------------------


def test_healthy_rows_carry_all_read_only_details() -> None:
    result = menu_model(
        make_health(
            updated_at=NOW - 3.0,
            bank=1,
            bank_label="Agents 7-12",
            revision=42,
        ),
        NOW,
    )
    assert result.rows == (
        "controller: running (pid 4242)",
        "feed: up",
        "pad: up",
        "tunnel: up",
        "bank: Agents 7-12",
        "revision: 42",
        "updated: 3s ago",
        "error: —",
    )


def test_degraded_rows_carry_the_last_safe_error() -> None:
    result = menu_model(
        make_health(
            tunnel=TunnelHealth.DOWN,
            last_error="ssh exited with code 255",
        ),
        NOW,
    )
    assert result.title == TITLE_DEGRADED
    assert "tunnel: down" in result.rows
    assert "error: ssh exited with code 255" in result.rows


def test_rows_are_exactly_the_eight_read_only_details() -> None:
    # The watchdog is read-only: every row is one of the eight fixed
    # informational keys, and the model carries no callbacks at all — the
    # only action lives in the shell's quit button.
    prefixes = (
        "controller: ",
        "feed: ",
        "pad: ",
        "tunnel: ",
        "bank: ",
        "revision: ",
        "updated: ",
        "error: ",
    )
    for result in (menu_model(None, NOW), model(), model(client=ClientState.STOPPED)):
        assert len(result.rows) == 8
        for row, prefix in zip(result.rows, prefixes, strict=True):
            assert row.startswith(prefix)


# -- fake UI seam lifecycle ------------------------------------------------------------


class FakeUI:
    """Implements the MenuBarUI protocol; the test drives the ticks."""

    def __init__(self) -> None:
        self.titles: list[str] = []
        self.rows: list[tuple[str, ...]] = []
        self.tick: Callable[[], None] | None = None
        self.interval: float | None = None

    def set_title(self, title: str) -> None:
        self.titles.append(title)

    def set_rows(self, rows: Sequence[str]) -> None:
        self.rows.append(tuple(rows))

    def run(self, tick: Callable[[], None], interval: float) -> int:
        self.tick = tick
        self.interval = interval
        return 0


def test_run_menubar_polls_the_file_and_tracks_every_transition(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    ui = FakeUI()
    now = NOW

    exit_code = run_menubar(ui, path, clock=lambda: now)

    # Before the first poll nothing optimistic was shown: the file does not
    # exist yet, so the very first title is dead.
    assert exit_code == 0
    assert ui.titles == [TITLE_DEAD]
    assert ui.interval == 1.0  # once per second
    assert ui.tick is not None

    # The controller comes up healthy.
    HealthWriter(path).write(make_health(updated_at=NOW))
    ui.tick()
    assert ui.titles[-1] == TITLE_HEALTHY

    # It degrades (feed down)...
    HealthWriter(path).write(make_health(updated_at=NOW, feed=LinkState.DOWN, feed_reason="stale"))
    ui.tick()
    assert ui.titles[-1] == TITLE_DEGRADED

    # ...then the heartbeat stops: the clock advances past the threshold
    # with no new writes, and the watchdog turns dead.
    now = NOW + STALE_AFTER + 1.0
    ui.tick()
    assert ui.titles[-1] == TITLE_DEAD

    # A clean controller stop is dead too, immediately.
    HealthWriter(path).write(make_health(updated_at=now, client=ClientState.STOPPED))
    ui.tick()
    assert ui.titles[-1] == TITLE_DEAD

    # Malformed content is dead, never optimistic and never echoed.
    path.write_text("{broken", "utf-8")
    ui.tick()
    assert ui.titles[-1] == TITLE_DEAD
    assert ui.rows[-1][0] == "controller: no readable health file"


# -- the thin rumps shell, through a fake rumps module ----------------------------------


class FakeMenuItem:
    def __init__(self, title: str) -> None:
        self.title = title


class FakeMenu:
    def __init__(self) -> None:
        self.items: list[FakeMenuItem] = []

    def add(self, item: FakeMenuItem) -> None:
        self.items.append(item)


class FakeApp:
    def __init__(self, name: str, title: str | None = None, quit_button: str = "Quit") -> None:
        self.name = name
        self.title = title
        self.quit_button = quit_button
        self.menu = FakeMenu()
        self.ran = False

    def run(self) -> None:
        self.ran = True


class FakeTimer:
    def __init__(self, callback: Callable[[Any], None], interval: float) -> None:
        self.callback = callback
        self.interval = interval
        self.started = False

    def start(self) -> None:
        self.started = True


class FakeRumps:
    App = FakeApp
    MenuItem = FakeMenuItem
    Timer = FakeTimer


def test_rumps_shell_builds_rows_once_then_updates_in_place() -> None:
    ui = RumpsUI(FakeRumps())
    ui.set_title(TITLE_DEAD)
    ui.set_rows(["controller: a", "feed: b"])
    ui.set_rows(["controller: c", "feed: d"])

    app = ui._app  # noqa: SLF001 - the seam under test
    assert isinstance(app, FakeApp)
    assert app.title == TITLE_DEAD
    assert app.quit_button == "Quit Menu Bar"
    assert [item.title for item in app.menu.items] == ["controller: c", "feed: d"]
    assert len(app.menu.items) == 2  # updated in place, never re-added


def test_rumps_shell_run_starts_the_timer_then_the_app(tmp_path: Path) -> None:
    ticks: list[int] = []
    ui = RumpsUI(FakeRumps())
    exit_code = ui.run(lambda: ticks.append(1), 1.0)

    app = ui._app  # noqa: SLF001
    assert isinstance(app, FakeApp)
    assert exit_code == 0
    assert app.ran is True


def test_run_menubar_over_the_rumps_shell_ticks_immediately(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    HealthWriter(path).write(make_health(updated_at=NOW))
    ui = RumpsUI(FakeRumps())

    exit_code = run_menubar(ui, path, clock=lambda: NOW)

    app = ui._app  # noqa: SLF001
    assert isinstance(app, FakeApp)
    assert exit_code == 0
    assert app.title == TITLE_HEALTHY
    assert len(app.menu.items) == 8
    assert app.menu.items[0].title == "controller: running (pid 4242)"


# -- CLI guard: no mac side effects off macOS -------------------------------------------


@pytest.mark.skipif(sys.platform == "darwin", reason="guard only fires off-macOS")
def test_mac_menubar_refuses_non_macos_before_anything_else(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    exit_code = main(["mac-menubar", "--health-file", str(tmp_path / "health.json")])
    err = capsys.readouterr().err
    assert exit_code == 2
    assert "macOS" in err
    assert "run it on the Mac" in err
