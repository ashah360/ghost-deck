"""Typed, deterministic demo scenario built through the real renderer.

The scenario is a scripted timeline of board states. Each step carries an
explicit :class:`LinkState` (``standby``/``down``/``live``) and the six
:class:`~ghost_deck.mac.board.LedFrame` values for *every* bank that exists
at that moment. All runtime board states are resolved by the real
:func:`~ghost_deck.mac.board.render_board` over real
:class:`~ghost_deck.snapshot.Snapshot` models; the one pre-control
``standby`` beat carries the renderer's own
:data:`~ghost_deck.mac.board.FACTORY_WHITE_FRAME` constant, because before
Ghost Deck takes control there is no runtime board state to render.
Key-press log lines are also pre-resolved here with the real deep-link and
acknowledgement helpers, so the browser page contains zero
status/colour/bank policy — it only displays.

Determinism: no clock, no randomness. ``generated_at`` values derive from a
fixed synthetic epoch, sessions carry obviously synthetic identifiers
(``demo-uid-NN``, ``demo-session-NN``, all-zero ``bc-`` UUIDs,
``example.invalid`` repository URLs), and the serialized bytes of two
consecutive generations are identical.

The document is versioned (``ghost-deck-demo/2``) and safe by construction:
no prompts, tokens, e-mail addresses, local paths, or real session/run ids
can appear, which the committed privacy-scan test asserts.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ..allocator import lowest_empty_slot
from ..domain import PROTOCOL_VERSION, DeckStatus, RegistryHealth, is_terminal
from ..mac.actions import cursor_deep_link, is_valid_bcid
from ..mac.board import (
    ACKED_BRIGHTNESS,
    EMPTY_FRAME,
    FACTORY_WHITE_FRAME,
    KEYS_PER_BANK,
    LINK_DOWN_FRAME,
    LedFrame,
    bank_count,
    bank_label,
    bank_slot,
    render_board,
    slot_frame,
    slot_view_at,
)
from ..snapshot import SlotView, Snapshot, SnapshotHealth, repo_display_name

#: Version tag of the scenario document schema the demo page consumes.
#: ``/2`` replaced the boolean ``connected`` with the explicit ``link_state``.
SCHEMA_ID = "ghost-deck-demo/2"

#: Fixed synthetic epoch for every timestamp in the scenario. Deliberately a
#: round, obviously artificial value — nothing here is a real observation.
DEMO_EPOCH = 1_800_000_000.0

#: Target frame rate the timeline is authored against (the exporter samples
#: the page at exactly this rate; the page itself is continuous).
FPS_HINT = 30

#: Timeline landmarks (ms) the export contact sheet samples: all three
#: outcome hues visible on Bank 1; the dial settled on Bank 2 with slot 7 lit.
OUTCOMES_LANDMARK_MS = 17_000
BANK_TWO_LANDMARK_MS = 23_200


# -- resolved document models ---------------------------------------------------


class LinkState(StrEnum):
    """The honest link state of one timeline step.

    ``standby`` is the pre-control state: Ghost Deck has not taken over the
    pad yet, so the keys wear their factory look. It is never conflated with
    ``live`` — a live link always carries a real rendered snapshot — nor with
    ``down``, which is an *explicit* feed failure after the client is active.
    """

    STANDBY = "standby"
    DOWN = "down"
    LIVE = "live"


class ScenarioFrame(BaseModel):
    """One already-resolved LED frame, serialized for the browser."""

    model_config = ConfigDict(frozen=True)

    color: str
    effect: str
    brightness: float
    speed: float


class ScenarioKey(BaseModel):
    """One Agent Key within one bank at one step: frame plus press script."""

    model_config = ConfigDict(frozen=True)

    slot: int
    occupied: bool
    frame: ScenarioFrame
    press_lines: tuple[str, ...]


class ScenarioBank(BaseModel):
    """One bank: ``index`` stays zero-based for code; ``display`` is the
    one-based user-facing name shown in the rail, captions, and logs."""

    model_config = ConfigDict(frozen=True)

    index: int
    label: str
    display: str
    keys: tuple[ScenarioKey, ...]


class LegendEntry(BaseModel):
    """One persistent legend row: a real resolved frame plus its meaning."""

    model_config = ConfigDict(frozen=True)

    label: str
    frame: ScenarioFrame


class ScenarioStep(BaseModel):
    """One timeline beat: full board state, active from ``at_ms`` onward."""

    model_config = ConfigDict(frozen=True)

    at_ms: int
    caption: str
    link_state: LinkState
    revision: int | None
    bank: int
    dial: str | None
    pressed_key: int | None
    events: tuple[str, ...]
    banks: tuple[ScenarioBank, ...]


class ScenarioDocument(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)

    schema_id: str = Field(alias="schema")
    device: str
    title: str
    protocol_version: int
    keys_per_bank: int
    fps_hint: int
    duration_ms: int
    legend: tuple[LegendEntry, ...]
    legend_note: str
    steps: tuple[ScenarioStep, ...]


# -- synthetic sessions ----------------------------------------------------------


@dataclass(frozen=True)
class _Session:
    """One scripted synthetic session occupying a sticky global slot."""

    number: int
    slot: int
    status: DeckStatus
    unread: bool


def demo_uid(number: int) -> str:
    return f"demo-uid-{number:02d}"


def demo_bcid(number: int) -> str:
    """A structurally valid but obviously synthetic Cursor session id."""
    return f"bc-00000000-0000-4000-8000-{number:012d}"


def demo_repo_url(number: int) -> str:
    """``example.invalid`` is reserved by RFC 2606 — it can never be real."""
    return f"https://example.invalid/ghost-deck-demo/sim-repo-{number:02d}"


def _slot_view(session: _Session) -> SlotView:
    url = demo_repo_url(session.number)
    return SlotView(
        slot=session.slot,
        uid=demo_uid(session.number),
        handle=f"demo-session-{session.number:02d}",
        status=session.status,
        unread=session.unread,
        runtime="cloud",
        repo_name=repo_display_name(None, url),
        repo_url=url,
        cursor_session_id=demo_bcid(session.number),
        latest_run_id=f"run-demo-{session.number:04d}",
        agents_ui_url=None,
        source_updated_at=DEMO_EPOCH,
        terminal_at=DEMO_EPOCH if is_terminal(session.status) else None,
    )


def _snapshot(revision: int, at_ms: int, sessions: Sequence[_Session]) -> Snapshot:
    return Snapshot(
        protocol_version=PROTOCOL_VERSION,
        revision=revision,
        generated_at=DEMO_EPOCH + at_ms / 1000.0,
        health=SnapshotHealth(registry=RegistryHealth.OK, flagged_handles=()),
        slots=tuple(_slot_view(s) for s in sorted(sessions, key=lambda s: s.slot)),
    )


# -- resolution through the real renderer -----------------------------------------


def _frame_payload(frame: LedFrame) -> ScenarioFrame:
    return ScenarioFrame(
        color=f"#{frame.color:06X}",
        effect=frame.effect.value,
        brightness=frame.brightness,
        speed=frame.speed,
    )


def _press_lines(
    snapshot: Snapshot | None, link_state: LinkState, bank: int, key_index: int
) -> tuple[str, ...]:
    """The exact log lines a press of this key produces, pre-resolved.

    Mirrors the Mac client's action policy through the same helpers it uses
    (:func:`bank_slot`, :func:`slot_view_at`, :func:`is_valid_bcid`,
    :func:`cursor_deep_link`, :func:`is_terminal`). The demo only ever *logs*
    the intent — it never opens Cursor.
    """
    key_no = key_index + 1
    if link_state is LinkState.STANDBY:
        return (f"key {key_no}: press ignored - deck standby",)
    if link_state is LinkState.DOWN:
        return (f"key {key_no}: press ignored - feed down",)
    slot = bank_slot(bank, key_index)
    view = slot_view_at(snapshot, slot)
    if view is None:
        return (f"key {key_no} (slot {slot}): empty - no action",)
    bcid = view.cursor_session_id
    if not is_valid_bcid(bcid):
        return (f"key {key_no} (slot {slot}): no navigable session id - no action",)
    assert bcid is not None
    lines = [f"key {key_no} (slot {slot}): deep link {cursor_deep_link(bcid)} [simulated]"]
    if view.unread and is_terminal(view.status):
        lines.append(f"key {key_no} (slot {slot}): ack intent uid={view.uid} [simulated]")
    return tuple(lines)


def bank_display(bank: int) -> str:
    """The one-based user-facing bank name: ``Bank 1 · Agents 1–6``.

    Only presentation is added here; the agent range still comes from the
    real :func:`bank_label` helper.
    """
    agents_range = bank_label(bank).replace("-", "\u2013")
    return f"Bank {bank + 1} \u00b7 {agents_range}"


def _banks(snapshot: Snapshot | None, link_state: LinkState) -> tuple[ScenarioBank, ...]:
    """Every existing bank, fully rendered by the real board renderer.

    Standby is the one deliberate exception: before Ghost Deck has taken
    control there is no runtime board state to render, so the six keys carry
    the renderer's own :data:`FACTORY_WHITE_FRAME` constant — never a
    ``live`` render faked just to obtain white frames.
    """
    if link_state is LinkState.STANDBY:
        keys = tuple(
            ScenarioKey(
                slot=bank_slot(0, key),
                occupied=False,
                frame=_frame_payload(FACTORY_WHITE_FRAME),
                press_lines=_press_lines(None, link_state, 0, key),
            )
            for key in range(KEYS_PER_BANK)
        )
        return (ScenarioBank(index=0, label=bank_label(0), display=bank_display(0), keys=keys),)
    banks = []
    for bank in range(bank_count(snapshot)):
        frames = render_board(snapshot, bank, link_state is LinkState.LIVE)
        keys = tuple(
            ScenarioKey(
                slot=bank_slot(bank, key),
                occupied=slot_view_at(snapshot, bank_slot(bank, key)) is not None,
                frame=_frame_payload(frames[key]),
                press_lines=_press_lines(snapshot, link_state, bank, key),
            )
            for key in range(KEYS_PER_BANK)
        )
        banks.append(
            ScenarioBank(index=bank, label=bank_label(bank), display=bank_display(bank), keys=keys)
        )
    return tuple(banks)


def _legend() -> tuple[LegendEntry, ...]:
    """The persistent key legend, every swatch a real resolved frame.

    Occupied looks go through the real :func:`slot_frame`; the empty and
    link-down looks are the renderer's own module constants. Nothing here is
    a second palette.
    """

    def sample(status: DeckStatus, *, unread: bool) -> ScenarioFrame:
        session = _Session(number=1, slot=1, status=status, unread=unread)
        return _frame_payload(slot_frame(_slot_view(session)))

    return (
        LegendEntry(label="empty", frame=_frame_payload(EMPTY_FRAME)),
        LegendEntry(label="idle", frame=sample(DeckStatus.IDLE, unread=False)),
        LegendEntry(label="running", frame=sample(DeckStatus.RUNNING, unread=False)),
        LegendEntry(label="completed", frame=sample(DeckStatus.COMPLETED, unread=True)),
        LegendEntry(label="failed / timeout", frame=sample(DeckStatus.FAILED, unread=True)),
        LegendEntry(label="cancelled", frame=sample(DeckStatus.CANCELLED, unread=True)),
        LegendEntry(label="link down", frame=_frame_payload(LINK_DOWN_FRAME)),
    )


# -- the scripted timeline ---------------------------------------------------------


class _Timeline:
    """Small imperative builder that keeps the scripted state honest.

    Sessions are dispatched through the real sticky allocator
    (:func:`lowest_empty_slot`), status changes bump the revision exactly the
    way the server's store would, and every step is resolved through
    :func:`render_board` at append time.
    """

    def __init__(self) -> None:
        self._sessions: list[_Session] = []
        self._revision = 0
        self._steps: list[ScenarioStep] = []

    def dispatch(self, status: DeckStatus) -> _Session:
        number = len(self._sessions) + 1
        slot = lowest_empty_slot(s.slot for s in self._sessions)
        session = _Session(number=number, slot=slot, status=status, unread=False)
        self._sessions.append(session)
        return session

    def transition(self, slot: int, status: DeckStatus, *, unread: bool) -> None:
        self._sessions = [
            replace(s, status=status, unread=unread) if s.slot == slot else s
            for s in self._sessions
        ]

    def step(
        self,
        at_ms: int,
        caption: str,
        *,
        link_state: LinkState,
        bank: int = 0,
        dial: str | None = None,
        pressed_key: int | None = None,
        events: Sequence[str] = (),
        bump_revision: bool = False,
    ) -> None:
        if bump_revision:
            self._revision += 1
        snapshot = _snapshot(self._revision, at_ms, self._sessions) if self._revision else None
        extra: list[str] = []
        if pressed_key is not None:
            extra.extend(_press_lines(snapshot, link_state, bank, pressed_key))
        self._steps.append(
            ScenarioStep(
                at_ms=at_ms,
                caption=caption,
                link_state=link_state,
                revision=(
                    self._revision
                    if link_state is LinkState.LIVE and snapshot is not None
                    else None
                ),
                bank=bank,
                dial=dial,
                pressed_key=pressed_key,
                events=tuple(events) + tuple(extra),
                banks=_banks(snapshot, link_state),
            )
        )

    def steps(self) -> tuple[ScenarioStep, ...]:
        return tuple(self._steps)


def build_scenario() -> ScenarioDocument:
    """The complete scripted demo: every beat the design brief requires."""
    t = _Timeline()

    t.step(
        0,
        "Standby \u00b7 Ghost Deck not in control \u00b7 factory white",
        link_state=LinkState.STANDBY,
        events=("pad: factory idle - deck standby",),
    )
    t.step(
        1200,
        "Client starting \u00b7 server link down",
        link_state=LinkState.DOWN,
        events=(
            f"mac client starting on {bank_display(0)}",
            "feed: connect failed - retrying",
        ),
    )
    t.step(
        2400,
        "Connected \u00b7 no sessions yet",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("feed: live revision=1", "board: no active sessions"),
    )

    first = t.dispatch(DeckStatus.IDLE)
    t.step(
        4800,
        "Dispatch lands on sticky slot 1 \u00b7 idle",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=(f"dispatch: sim-repo-{first.number:02d} -> slot {first.slot}",),
    )
    t.transition(1, DeckStatus.RUNNING, unread=False)
    t.step(
        6800,
        "Slot 1 running",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("status: slot 1 running",),
    )

    second = t.dispatch(DeckStatus.RUNNING)
    t.step(
        8800,
        "Second session fills slot 2 \u00b7 slot 1 never shifts",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=(f"dispatch: sim-repo-{second.number:02d} -> slot {second.slot}",),
    )
    third = t.dispatch(DeckStatus.RUNNING)
    t.step(
        10600,
        "Third session fills slot 3",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=(f"dispatch: sim-repo-{third.number:02d} -> slot {third.slot}",),
    )

    t.transition(1, DeckStatus.COMPLETED, unread=True)
    t.step(
        12400,
        "Slot 1 completed \u00b7 unread",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("status: slot 1 completed (unread)",),
    )
    t.transition(2, DeckStatus.FAILED, unread=True)
    t.step(
        14200,
        "Slot 2 failed \u00b7 unread",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("status: slot 2 failed (unread)",),
    )
    t.transition(3, DeckStatus.CANCELLED, unread=True)
    t.step(
        16000,
        "Slot 3 cancelled \u00b7 unread",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("status: slot 3 cancelled (unread)",),
    )

    t.step(
        17600,
        "Key 1 pressed \u00b7 deep link and ack \u00b7 simulated only",
        link_state=LinkState.LIVE,
        pressed_key=0,
    )
    t.transition(1, DeckStatus.COMPLETED, unread=False)
    t.step(
        19200,
        "Slot 1 acknowledged \u00b7 dims to the grace look",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=("status: slot 1 acknowledged - dimmed",),
    )

    for status in (DeckStatus.RUNNING, DeckStatus.RUNNING, DeckStatus.IDLE, DeckStatus.RUNNING):
        t.dispatch(status)
    t.step(
        20800,
        "Seven sessions \u00b7 a second bank exists",
        link_state=LinkState.LIVE,
        bump_revision=True,
        events=(
            "dispatch: sim-repo-04 -> slot 4",
            "dispatch: sim-repo-05 -> slot 5",
            "dispatch: sim-repo-06 -> slot 6",
            "dispatch: sim-repo-07 -> slot 7",
        ),
    )
    t.step(
        22600,
        f"Dial clockwise \u00b7 {bank_display(1)}",
        link_state=LinkState.LIVE,
        bank=1,
        dial="cw",
        events=(f"dial: {bank_display(1)}",),
    )
    t.step(
        24400,
        f"Dial press \u00b7 back to {bank_display(0)}",
        link_state=LinkState.LIVE,
        bank=0,
        dial="press",
        events=(f"dial: press -> {bank_display(0)}",),
    )

    t.step(
        26200,
        "Network loss \u00b7 the whole board breathes amber",
        link_state=LinkState.DOWN,
        events=("feed: stream lost - retrying", "board: link-down overlay"),
    )
    t.step(
        28000,
        "Reconnected \u00b7 Bank 1 restored \u00b7 revision 10",
        link_state=LinkState.LIVE,
        events=("feed: live revision=10", "board: current snapshot rendered"),
    )

    return ScenarioDocument(
        schema=SCHEMA_ID,
        device="Codex Micro",
        title="Ghost Deck demo",
        protocol_version=PROTOCOL_VERSION,
        keys_per_bank=KEYS_PER_BANK,
        fps_hint=FPS_HINT,
        duration_ms=30000,
        legend=_legend(),
        legend_note=(f"acknowledged terminal dims to {round(ACKED_BRIGHTNESS * 100)}% brightness"),
        steps=t.steps(),
    )


# -- serialization ------------------------------------------------------------------


def scenario_json_bytes(document: ScenarioDocument) -> bytes:
    """Canonical bytes: sorted keys, two-space indent, trailing newline."""
    payload = document.model_dump(mode="json", by_alias=True)
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("ascii")


def scenario_js_bytes(document: ScenarioDocument) -> bytes:
    """A ``file://``-loadable mirror of the JSON (fetch is blocked on file URLs)."""
    body = scenario_json_bytes(document).rstrip(b"\n")
    header = b"// Generated by ghost_deck.demo.scenario - byte-identical to scenario.json.\n"
    return header + b"window.GHOST_DECK_SCENARIO = " + body + b";\n"


def write_demo_files(demo_dir: Path) -> tuple[Path, Path]:
    """Write ``scenario.json`` and ``scenario.js`` under ``demo_dir``."""
    document = build_scenario()
    json_path = demo_dir / "scenario.json"
    js_path = demo_dir / "scenario.js"
    json_path.write_bytes(scenario_json_bytes(document))
    js_path.write_bytes(scenario_js_bytes(document))
    return json_path, js_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate the Ghost Deck demo scenario files.")
    parser.add_argument(
        "--demo-dir",
        type=Path,
        default=Path("demo"),
        help="directory holding the demo page (default: ./demo)",
    )
    args = parser.parse_args(argv)
    json_path, js_path = write_demo_files(args.demo_dir)
    print(f"wrote {json_path} and {js_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover - thin module entry point
    raise SystemExit(main())
