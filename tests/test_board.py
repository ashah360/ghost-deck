"""Pure board renderer: exact frames for every state, bank math, no shifting."""

from __future__ import annotations

import time

import pytest

from ghost_deck.domain import DeckStatus, RegistryHealth
from ghost_deck.mac.board import (
    ACKED_BRIGHTNESS,
    BREATH_SPEED,
    COLOR_CANCELLED,
    COLOR_COMPLETED,
    COLOR_FAILURE,
    COLOR_RUNNING,
    COLOR_WHITE,
    EMPTY_BRIGHTNESS,
    EMPTY_FRAME,
    FACTORY_WHITE_FRAME,
    FULL_BRIGHTNESS,
    KEYS_PER_BANK,
    LINK_DOWN_FRAME,
    RUNNING_BREATH_SPEED,
    LedEffect,
    LedFrame,
    bank_count,
    bank_label,
    bank_slot,
    clamp_bank,
    render_board,
    slot_frame,
    slot_view_at,
)
from ghost_deck.snapshot import SlotView, Snapshot, SnapshotHealth


def make_view(slot: int, status: DeckStatus, *, unread: bool = False) -> SlotView:
    return SlotView(
        slot=slot,
        uid=f"uid-{slot}",
        handle=f"handle-{slot}",
        status=status,
        unread=unread,
        runtime="cloud",
        repo_name="demo-repo",
        repo_url="https://github.com/example/demo-repo",
        cursor_session_id="bc-00000000-0000-4000-8000-000000000001",
        latest_run_id="run-00000000-0000-4000-8000-0000000000a1",
        agents_ui_url=None,
        source_updated_at=1_785_000_000.0,
        terminal_at=(
            1_785_000_000.0 if status not in (DeckStatus.IDLE, DeckStatus.RUNNING) else None
        ),
    )


def make_snapshot(*views: SlotView, revision: int = 1) -> Snapshot:
    return Snapshot(
        protocol_version=1,
        revision=revision,
        generated_at=time.time(),
        health=SnapshotHealth(registry=RegistryHealth.OK, flagged_handles=()),
        slots=tuple(sorted(views, key=lambda view: view.slot)),
    )


# -- per-slot frames ------------------------------------------------------------


def solid(color: int, brightness: float) -> LedFrame:
    return LedFrame(color=color, effect=LedEffect.SOLID, brightness=brightness, speed=0.0)


#: A dispatched/running session pulses: blue shallow-breath at the vendor's
#: selected-thread cadence, full target brightness.
RUNNING_FRAME = LedFrame(
    color=COLOR_RUNNING,
    effect=LedEffect.SHALLOW_BREATH,
    brightness=FULL_BRIGHTNESS,
    speed=RUNNING_BREATH_SPEED,
)


EXPECTED_FRAMES: list[tuple[DeckStatus, bool, LedFrame]] = [
    (DeckStatus.IDLE, False, solid(COLOR_WHITE, FULL_BRIGHTNESS)),
    (DeckStatus.IDLE, True, solid(COLOR_WHITE, FULL_BRIGHTNESS)),
    (DeckStatus.RUNNING, False, RUNNING_FRAME),
    (DeckStatus.RUNNING, True, RUNNING_FRAME),
    (DeckStatus.COMPLETED, True, solid(COLOR_COMPLETED, FULL_BRIGHTNESS)),
    (DeckStatus.COMPLETED, False, solid(COLOR_COMPLETED, ACKED_BRIGHTNESS)),
    (DeckStatus.FAILED, True, solid(COLOR_FAILURE, FULL_BRIGHTNESS)),
    (DeckStatus.FAILED, False, solid(COLOR_FAILURE, ACKED_BRIGHTNESS)),
    (DeckStatus.TIMEOUT, True, solid(COLOR_FAILURE, FULL_BRIGHTNESS)),
    (DeckStatus.TIMEOUT, False, solid(COLOR_FAILURE, ACKED_BRIGHTNESS)),
    (DeckStatus.CANCELLED, True, solid(COLOR_CANCELLED, FULL_BRIGHTNESS)),
    (DeckStatus.CANCELLED, False, solid(COLOR_CANCELLED, ACKED_BRIGHTNESS)),
]


@pytest.mark.parametrize(("status", "unread", "expected"), EXPECTED_FRAMES)
def test_every_status_unread_combination(
    status: DeckStatus, unread: bool, expected: LedFrame
) -> None:
    assert slot_frame(make_view(1, status, unread=unread)) == expected


def test_expected_frames_cover_the_entire_status_vocabulary() -> None:
    covered = {(status, unread) for status, unread, _frame in EXPECTED_FRAMES}
    assert covered == {(status, unread) for status in DeckStatus for unread in (True, False)}


def test_empty_frame_is_very_dim_breathing_white() -> None:
    assert EMPTY_FRAME.color == COLOR_WHITE
    assert EMPTY_FRAME.effect is LedEffect.SHALLOW_BREATH
    assert EMPTY_FRAME.brightness == EMPTY_BRIGHTNESS
    assert EMPTY_FRAME.brightness < ACKED_BRIGHTNESS < FULL_BRIGHTNESS


def test_link_down_frame_is_breathing_amber() -> None:
    assert LINK_DOWN_FRAME.color == COLOR_CANCELLED
    assert LINK_DOWN_FRAME.effect is LedEffect.SHALLOW_BREATH
    assert LINK_DOWN_FRAME.speed == BREATH_SPEED


def test_running_frame_pulses_blue_at_the_vendor_selected_thread_cadence() -> None:
    frame = slot_frame(make_view(1, DeckStatus.RUNNING))
    assert frame == RUNNING_FRAME
    assert frame.effect is LedEffect.SHALLOW_BREATH
    assert frame.brightness == FULL_BRIGHTNESS
    assert frame.speed == RUNNING_BREATH_SPEED == 0.4
    # Visibly more active than the calm empty/link-down cadence.
    assert RUNNING_BREATH_SPEED > BREATH_SPEED


def test_factory_white_frame_matches_the_vendor_idle_look() -> None:
    assert solid(COLOR_WHITE, FULL_BRIGHTNESS) == FACTORY_WHITE_FRAME


# -- board rendering --------------------------------------------------------------


def test_empty_snapshot_renders_six_empty_frames() -> None:
    frames = render_board(make_snapshot(), 0, True)
    assert frames == (EMPTY_FRAME,) * KEYS_PER_BANK


def test_link_down_overrides_any_snapshot() -> None:
    snapshot = make_snapshot(make_view(1, DeckStatus.RUNNING))
    assert render_board(snapshot, 0, False) == (LINK_DOWN_FRAME,) * KEYS_PER_BANK


def test_no_snapshot_renders_the_disconnected_overlay() -> None:
    assert render_board(None, 0, True) == (LINK_DOWN_FRAME,) * KEYS_PER_BANK
    assert render_board(None, 0, False) == (LINK_DOWN_FRAME,) * KEYS_PER_BANK


def test_slots_render_at_their_sticky_positions_without_shifting() -> None:
    # Only slot 4 is active: key index 3 lights, everything else stays empty.
    snapshot = make_snapshot(make_view(4, DeckStatus.RUNNING))
    frames = render_board(snapshot, 0, True)
    assert frames[3] == RUNNING_FRAME
    assert [frames[index] for index in (0, 1, 2, 4, 5)] == [EMPTY_FRAME] * 5


def test_releasing_a_lower_slot_never_moves_a_higher_one() -> None:
    before = render_board(
        make_snapshot(make_view(2, DeckStatus.RUNNING), make_view(5, DeckStatus.IDLE)), 0, True
    )
    after = render_board(make_snapshot(make_view(5, DeckStatus.IDLE)), 0, True)
    assert before[4] == after[4] == solid(COLOR_WHITE, FULL_BRIGHTNESS)
    assert after[1] == EMPTY_FRAME


def test_second_bank_maps_slots_seven_through_twelve() -> None:
    snapshot = make_snapshot(
        make_view(7, DeckStatus.RUNNING),
        make_view(12, DeckStatus.COMPLETED, unread=True),
    )
    frames = render_board(snapshot, 1, True)
    assert frames[0] == RUNNING_FRAME
    assert frames[5] == solid(COLOR_COMPLETED, FULL_BRIGHTNESS)
    assert [frames[index] for index in (1, 2, 3, 4)] == [EMPTY_FRAME] * 4
    # The same snapshot on bank 0 shows nothing: no cross-bank bleed.
    assert render_board(snapshot, 0, True) == (EMPTY_FRAME,) * KEYS_PER_BANK


def test_rendering_is_pure() -> None:
    snapshot = make_snapshot(make_view(1, DeckStatus.RUNNING))
    assert render_board(snapshot, 0, True) == render_board(snapshot, 0, True)


# -- bank math ---------------------------------------------------------------------


def test_bank_count_minimum_is_one() -> None:
    assert bank_count(None) == 1
    assert bank_count(make_snapshot()) == 1


@pytest.mark.parametrize(
    ("highest_slot", "expected"),
    [(1, 1), (6, 1), (7, 2), (12, 2), (13, 3)],
)
def test_bank_count_follows_the_highest_active_slot(highest_slot: int, expected: int) -> None:
    assert bank_count(make_snapshot(make_view(highest_slot, DeckStatus.RUNNING))) == expected


def test_clamp_bank_when_banks_shrink() -> None:
    one_bank = make_snapshot(make_view(3, DeckStatus.RUNNING))
    assert clamp_bank(4, one_bank) == 0
    two_banks = make_snapshot(make_view(8, DeckStatus.RUNNING))
    assert clamp_bank(4, two_banks) == 1
    assert clamp_bank(1, two_banks) == 1
    assert clamp_bank(-2, two_banks) == 0
    assert clamp_bank(3, None) == 0


def test_bank_slot_mapping_is_one_based() -> None:
    assert [bank_slot(0, key) for key in range(6)] == [1, 2, 3, 4, 5, 6]
    assert [bank_slot(1, key) for key in range(6)] == [7, 8, 9, 10, 11, 12]
    assert bank_slot(2, 0) == 13


def test_bank_label_names_the_agent_range() -> None:
    assert bank_label(0) == "Agents 1-6"
    assert bank_label(1) == "Agents 7-12"
    assert bank_label(2) == "Agents 13-18"


def test_slot_view_at_finds_only_the_exact_slot() -> None:
    snapshot = make_snapshot(make_view(2, DeckStatus.RUNNING))
    view = slot_view_at(snapshot, 2)
    assert view is not None and view.slot == 2
    assert slot_view_at(snapshot, 1) is None
    assert slot_view_at(None, 2) is None
