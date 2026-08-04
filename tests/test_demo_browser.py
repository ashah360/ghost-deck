"""Browser tests for the demo page: real Chromium/Chrome over file://.

Skipped cleanly when no local Chromium/Chrome executable exists; on a dev
machine with one installed these run headlessly and verify the whole page
contract: zero console errors, the ``window.ghostDeckDemo`` API, exact
colours/effects at known timeline positions, the interactive controls and
log, reduced-motion behaviour, and byte-identical rendered frames across two
separate browser launches.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ghost_deck.demo.export import _DETERMINISM_ARGS, find_browser, frame_timestamps_ms

playwright_sync = pytest.importorskip("playwright.sync_api")

BROWSER_PATH = find_browser()
pytestmark = pytest.mark.skipif(
    BROWSER_PATH is None, reason="no local Chromium/Chrome executable found"
)

DEMO_URL = (Path(__file__).parent.parent / "demo" / "index.html").resolve().as_uri()


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with playwright_sync.sync_playwright() as playwright:
        launched = playwright.chromium.launch(
            executable_path=BROWSER_PATH, headless=True, args=_DETERMINISM_ARGS
        )
        yield launched
        launched.close()


def new_page(browser: Any, *, url: str = DEMO_URL, **context_kwargs: Any) -> tuple[Any, list[str]]:
    context = browser.new_context(
        viewport={"width": 1920, "height": 1080}, device_scale_factor=1, **context_kwargs
    )
    page = context.new_page()
    errors: list[str] = []
    page.on(
        "console",
        lambda message: errors.append(message.text) if message.type == "error" else None,
    )
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function("() => window.ghostDeckDemo !== undefined")
    page.evaluate("() => window.ghostDeckDemo.ready")
    return page, errors


def seek(page: Any, ms: float) -> None:
    page.evaluate("t => window.ghostDeckDemo.seek(t)", ms)


def key_data(page: Any, key: int) -> dict[str, str]:
    data = page.evaluate(
        "k => ({...document.querySelector(`.agent-key[data-key='${k}']`).dataset})", key
    )
    return {str(name): str(value) for name, value in data.items()}


def test_local_load_and_full_sweep_produce_zero_console_errors(browser: Any) -> None:
    page, errors = new_page(browser)
    step_times = page.evaluate("() => window.GHOST_DECK_SCENARIO.steps.map(s => s.at_ms)")
    for at_ms in step_times:
        seek(page, at_ms)
        seek(page, at_ms + 900)
    page.click("#btn-play")
    page.wait_for_timeout(200)
    page.click("#btn-play")
    page.click(".agent-key[data-key='0']")
    page.click("#btn-dial-cw")
    page.click("#btn-reset")
    assert errors == []
    page.context.close()


def test_ready_duration_and_deterministic_seek(browser: Any) -> None:
    page, _ = new_page(browser, url=DEMO_URL + "?export=1")
    assert page.evaluate("() => window.ghostDeckDemo.durationMs") == 30000
    assert page.evaluate("() => document.body.classList.contains('export')")
    seek(page, 7000)
    first = key_data(page, 0)
    seek(page, 26500)
    seek(page, 7000)
    assert key_data(page, 0) == first
    assert page.evaluate("() => document.getElementById('stage').dataset.ms") == "7000"
    page.context.close()


def test_colors_and_effects_track_the_real_renderer(browser: Any) -> None:
    page, _ = new_page(browser, url=DEMO_URL + "?export=1")

    seek(page, 0)  # standby: Ghost Deck not in control, all factory white
    for key in range(6):
        data = key_data(page, key)
        assert (data["color"], data["effect"], data["lum"]) == ("#FFFFFF", "solid", "1.0000")
    assert page.inner_text("#link-text") == "standby"
    assert page.inner_text("#revision-text") == "\u2014"

    seek(page, 1200)  # explicit startup link down: synchronized amber breath
    for key in range(6):
        data = key_data(page, key)
        assert data["color"] == "#FF6D00"
        assert data["effect"] == "shallow-breath"
    assert page.inner_text("#link-text") == "link down"
    assert page.inner_text("#revision-text") == "\u2014"

    seek(page, 3000)  # connected, empty: very dim breathing white
    data = key_data(page, 0)
    assert (data["color"], data["effect"], data["brightness"]) == (
        "#FFFFFF",
        "shallow-breath",
        "0.1",
    )

    seek(page, 5000)  # sticky slot 1, assigned idle: brighter solid white
    data = key_data(page, 0)
    assert (data["color"], data["effect"], data["lum"]) == ("#FFFFFF", "solid", "1.0000")

    seek(page, 7000)  # running: blue shallow-breath, visibly pulsing
    data = key_data(page, 0)
    assert (data["color"], data["effect"]) == ("#304FFE", "shallow-breath")
    pulse_first = data["lum"]
    seek(page, 7600)  # the running breath phase advances between timestamps
    assert key_data(page, 0)["lum"] != pulse_first

    seek(page, 17000)  # outcomes: green / red / amber, all unread
    assert [key_data(page, k)["color"] for k in range(3)] == ["#00FF4C", "#FF0033", "#FF6D00"]

    seek(page, 19500)  # acknowledged terminal dims
    data = key_data(page, 0)
    assert (data["color"], data["brightness"], data["lum"]) == ("#00FF4C", "0.25", "0.2500")

    seek(page, 23000)  # dial moved to Bank 2, slot 7 lit
    assert page.inner_text("#bank-text") == "Bank 2 \u00b7 Agents 7\u201312"
    assert page.inner_text("#caption") == "Dial clockwise \u00b7 Bank 2 \u00b7 Agents 7\u201312"
    assert key_data(page, 0)["color"] == "#304FFE"
    assert key_data(page, 0)["slot"] == "7"

    seek(page, 26500)  # network loss
    assert page.inner_text("#link-text") == "link down"
    assert key_data(page, 3)["color"] == "#FF6D00"

    seek(page, 29000)  # reconnect: latest full bank
    assert page.inner_text("#bank-text") == "Bank 1 \u00b7 Agents 1\u20136"
    assert page.inner_text("#caption") == "Reconnected \u00b7 Bank 1 restored \u00b7 revision 10"
    assert page.inner_text("#link-text") == "live"
    assert page.inner_text("#revision-text") == "10"
    assert key_data(page, 0)["lum"] == "0.2500"
    page.context.close()


def test_playback_controls_and_scrubber(browser: Any) -> None:
    page, _ = new_page(browser)
    assert page.inner_text("#btn-play") == "Play"
    page.click("#btn-play")
    assert page.inner_text("#btn-play") == "Pause"
    page.wait_for_timeout(300)
    page.click("#btn-play")
    ms = int(page.evaluate("() => document.getElementById('stage').dataset.ms"))
    assert ms > 0
    page.wait_for_timeout(150)
    assert int(page.evaluate("() => document.getElementById('stage').dataset.ms")) == ms
    page.evaluate(
        "() => { const s = document.getElementById('scrubber');"
        " s.value = '12500'; s.dispatchEvent(new Event('input')); }"
    )
    assert page.evaluate("() => document.getElementById('stage').dataset.ms") == "12500"
    page.click("#btn-reset")
    assert page.evaluate("() => document.getElementById('stage').dataset.ms") == "0"
    assert page.inner_text("#btn-play") == "Play"
    page.context.close()


def test_key_click_logs_simulated_deep_link(browser: Any) -> None:
    # That the click also launches nothing is proven separately by the
    # navigation-sentinel tests below; the page URL alone cannot show that.
    page, _ = new_page(browser)
    seek(page, 17000)  # slot 1 is completed and unread
    page.click(".agent-key[data-key='0']")
    log = page.inner_text("#log")
    assert (
        "deep link cursor://anysphere.cursor-deeplink/background-agent"
        "?bcId=bc-00000000-0000-4000-8000-000000000001 [simulated]"
    ) in log
    assert "ack intent uid=demo-uid-01 [simulated]" in log

    seek(page, 1200)  # feed down: presses are logged no-ops
    page.click(".agent-key[data-key='2']")
    assert "key 3: press ignored - feed down" in page.inner_text("#log")

    seek(page, 0)  # standby: the deck is not in control, presses do nothing
    page.click(".agent-key[data-key='4']")
    assert "key 5: press ignored - deck standby" in page.inner_text("#log")
    page.context.close()


def test_dial_buttons_page_through_resolved_banks(browser: Any) -> None:
    page, _ = new_page(browser)
    seek(page, 21500)  # two banks exist, scripted bank 0
    assert page.inner_text("#bank-text") == "Bank 1 \u00b7 Agents 1\u20136"
    page.click("#btn-dial-cw")
    assert page.inner_text("#bank-text") == "Bank 2 \u00b7 Agents 7\u201312"
    assert key_data(page, 0)["slot"] == "7"
    assert "dial: Bank 2 \u00b7 Agents 7\u201312" in page.inner_text("#log")
    page.click("#btn-dial-press")
    assert page.inner_text("#bank-text") == "Bank 1 \u00b7 Agents 1\u20136"
    assert key_data(page, 0)["slot"] == "1"
    page.context.close()


def test_legend_renders_the_scenario_frames_only(browser: Any) -> None:
    page, _ = new_page(browser)
    rows = page.evaluate(
        "() => [...document.querySelectorAll('#legend li')].map(li => ({"
        "  label: li.lastChild.textContent,"
        "  color: li.querySelector('.swatch').dataset.color,"
        "  effect: li.querySelector('.swatch').dataset.effect,"
        "}))"
    )
    expected = page.evaluate(
        "() => window.GHOST_DECK_SCENARIO.legend.map(e => ({"
        "  label: e.label, color: e.frame.color, effect: e.frame.effect,"
        "}))"
    )
    assert rows == expected
    assert len(rows) == 7
    assert page.inner_text("#legend-note") == "acknowledged terminal dims to 25% brightness"
    page.context.close()


def test_reduced_motion_flattens_breathing_in_interactive_mode(browser: Any) -> None:
    reduced, _ = new_page(browser, reduced_motion="reduce")
    assert reduced.evaluate("() => document.body.classList.contains('reduced-motion')")
    seek(reduced, 3000)
    first = key_data(reduced, 0)["lum"]
    seek(reduced, 4200)
    assert key_data(reduced, 0)["lum"] == first  # no pulse under reduced motion
    reduced.context.close()

    normal, _ = new_page(browser)
    seek(normal, 3000)
    moving_first = key_data(normal, 0)["lum"]
    seek(normal, 4200)
    assert key_data(normal, 0)["lum"] != moving_first  # breath phase advances
    normal.context.close()


# -- navigation sentinel: the demo must never attempt to open Cursor ---------------

#: Runs before any page script: traps the escape hatches JavaScript *can*
#: intercept. ``location.href``/``assign``/``replace`` are unforgeable in
#: Chromium, so those are caught below at the browser level via CDP
#: navigation events instead (verified: a ``cursor://`` href assignment
#: fires ``Page.frameRequestedNavigation`` plus a request event).
_NAV_TRAP_SCRIPT = """
(() => {
  window.__ghostDeckNavAttempts = [];
  const record = (kind, target) => {
    window.__ghostDeckNavAttempts.push(kind + " " + target);
  };
  window.open = function (url) { record("window.open", String(url)); return null; };
  try {
    Location.prototype.assign = function (url) { record("location.assign", String(url)); };
    Location.prototype.replace = function (url) { record("location.replace", String(url)); };
  } catch (e) { /* unforgeable in this engine; CDP covers these */ }
  addEventListener("click", (event) => {
    const target = event.target;
    const anchor = target && target.closest ? target.closest("a[href]") : null;
    if (anchor) record("anchor", anchor.href);
  }, true);
})();
"""

#: Every legitimate URL the page may touch lives under the demo directory.
_ALLOWED_URI_PREFIX = (Path(__file__).parent.parent / "demo").resolve().as_uri() + "/"


class NavigationSentinel:
    """Records every attempted navigation, request, popup, or protocol
    launch that is not the demo's own local asset loading."""

    def __init__(self, browser: Any, url: str = DEMO_URL) -> None:
        self.attempts: list[str] = []
        self.context = browser.new_context(
            viewport={"width": 1920, "height": 1080}, device_scale_factor=1
        )
        self.context.add_init_script(_NAV_TRAP_SCRIPT)
        self.page = self.context.new_page()
        cdp = self.context.new_cdp_session(self.page)
        cdp.send("Page.enable")
        cdp.on(
            "Page.frameRequestedNavigation",
            lambda event: self._record("cdp-requested-navigation", event.get("url", "")),
        )
        cdp.on(
            "Page.frameScheduledNavigation",
            lambda event: self._record("cdp-scheduled-navigation", event.get("url", "")),
        )
        self.page.on("request", lambda request: self._record("request", request.url))
        self.page.on("framenavigated", lambda frame: self._record("framenavigated", frame.url))
        self.page.on("popup", lambda popup: self._record("popup", popup.url))
        self.page.goto(url)
        self.page.wait_for_function("() => window.ghostDeckDemo !== undefined")
        self.page.evaluate("() => window.ghostDeckDemo.ready")

    def _record(self, kind: str, url: str) -> None:
        if url.startswith(_ALLOWED_URI_PREFIX) or url == "about:blank":
            return
        self.attempts.append(f"{kind} {url}")

    def collect(self) -> list[str]:
        self.page.wait_for_timeout(300)  # CDP/network events arrive async
        in_page = self.page.evaluate("() => window.__ghostDeckNavAttempts")
        return self.attempts + [str(line) for line in in_page]

    def close(self) -> None:
        self.context.close()


def test_navigation_sentinel_catches_deliberately_injected_launches(browser: Any) -> None:
    """Harness self-proof: every escape hatch, deliberately fired, is seen.

    This is what makes the regression below meaningful — with an injected
    ``window.location.href = 'cursor://...'`` (or window.open, or an anchor
    click) the sentinel reports it and the empty-attempts assertion would
    fail.
    """
    deep_link = "cursor://anysphere.cursor-deeplink/background-agent?bcId=bc-injected"
    sentinel = NavigationSentinel(browser)
    sentinel.page.evaluate(f"() => {{ window.location.href = '{deep_link}'; }}")
    sentinel.page.evaluate(f"() => {{ window.open('{deep_link}'); }}")
    sentinel.page.evaluate(
        "link => { const a = document.createElement('a'); a.href = link;"
        " document.body.appendChild(a); a.click(); a.remove(); }",
        deep_link,
    )
    attempts = sentinel.collect()
    sentinel.close()
    assert any(
        line.startswith(("cdp-requested-navigation", "cdp-scheduled-navigation", "request"))
        for line in attempts
    ), attempts  # the unforgeable location.href path is caught at browser level
    assert any(line.startswith("window.open") for line in attempts), attempts
    assert any(line.startswith("anchor") for line in attempts), attempts
    assert all(deep_link in line for line in attempts), attempts


def test_demo_interactions_never_attempt_any_navigation_or_launch(browser: Any) -> None:
    """The regression itself: a full interaction sweep — presses on running,
    terminal-unread, acknowledged, and empty keys, presses while the feed is
    down, dial paging, and playback — produces zero navigation attempts of
    any kind. Logging is the only effect."""
    sentinel = NavigationSentinel(browser)
    page = sentinel.page
    for at_ms in (1200, 3000, 7000, 17000, 19500, 21500, 26500):
        page.evaluate("t => window.ghostDeckDemo.seek(t)", at_ms)
        for key in range(6):
            page.click(f".agent-key[data-key='{key}']")
    page.evaluate("t => window.ghostDeckDemo.seek(t)", 17000)
    page.click(".agent-key[data-key='0']")
    log_text = page.inner_text("#log")  # read before reset rebuilds the log
    page.click("#btn-dial-cw")
    page.click("#btn-dial-press")
    page.click("#btn-dial-cc")
    page.click("#btn-play")
    page.wait_for_timeout(200)
    page.click("#btn-play")
    page.click("#btn-reset")
    attempts = sentinel.collect()
    sentinel.close()
    assert attempts == []
    assert "deep link cursor://" in log_text  # the presses did log their intent


def test_selected_frames_hash_identically_across_two_launches() -> None:
    """Two consecutive, fully separate browser runs render identical bytes."""
    sample_indexes = (30, 372, 706, 899)
    timestamps = frame_timestamps_ms(30000)

    def run_once() -> list[str]:
        digests = []
        with playwright_sync.sync_playwright() as playwright:
            launched = playwright.chromium.launch(
                executable_path=BROWSER_PATH, headless=True, args=_DETERMINISM_ARGS
            )
            context = launched.new_context(
                viewport={"width": 1920, "height": 1080}, device_scale_factor=1
            )
            page = context.new_page()
            page.goto(DEMO_URL + "?export=1")
            page.wait_for_function("() => window.ghostDeckDemo !== undefined")
            page.evaluate("() => window.ghostDeckDemo.ready")
            for index in sample_indexes:
                seek(page, timestamps[index])
                digests.append(hashlib.sha256(page.screenshot()).hexdigest())
            launched.close()
        return digests

    def run_isolated() -> list[str]:
        # Each run gets its own thread: a fresh Playwright driver and event
        # loop, fully independent of the module fixture's sync context.
        result: list[list[str]] = []
        failure: list[BaseException] = []

        def target() -> None:
            try:
                result.append(run_once())
            except BaseException as exc:  # surfaced below on the test thread
                failure.append(exc)

        thread = threading.Thread(target=target, name="demo-determinism-run")
        thread.start()
        thread.join()
        if failure:
            raise failure[0]
        return result[0]

    assert run_isolated() == run_isolated()
