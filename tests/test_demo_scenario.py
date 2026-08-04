"""Demo scenario generator: exact real frames, sticky slots, safe synthetic data."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ghost_deck.demo.scenario import (
    SCHEMA_ID,
    LinkState,
    ScenarioDocument,
    ScenarioFrame,
    ScenarioStep,
    build_scenario,
    scenario_js_bytes,
    scenario_json_bytes,
)
from ghost_deck.domain import PROTOCOL_VERSION
from ghost_deck.mac.board import (
    ACKED_BRIGHTNESS,
    BREATH_SPEED,
    EMPTY_BRIGHTNESS,
    FULL_BRIGHTNESS,
    KEYS_PER_BANK,
    RUNNING_BREATH_SPEED,
)

REPO_ROOT = Path(__file__).parent.parent
DEMO_DIR = REPO_ROOT / "demo"

DOCUMENT = build_scenario()

#: The exact serialized looks the real renderer produces (see mac/board.py).
LINK_DOWN = ScenarioFrame(color="#FF6D00", effect="shallow-breath", brightness=1.0, speed=0.25)
EMPTY = ScenarioFrame(
    color="#FFFFFF", effect="shallow-breath", brightness=EMPTY_BRIGHTNESS, speed=BREATH_SPEED
)
FACTORY_WHITE = ScenarioFrame(color="#FFFFFF", effect="solid", brightness=1.0, speed=0.0)
IDLE_WHITE = ScenarioFrame(color="#FFFFFF", effect="solid", brightness=1.0, speed=0.0)
RUNNING_BLUE = ScenarioFrame(
    color="#304FFE", effect="shallow-breath", brightness=1.0, speed=RUNNING_BREATH_SPEED
)
COMPLETED_GREEN = ScenarioFrame(color="#00FF4C", effect="solid", brightness=1.0, speed=0.0)
FAILED_RED = ScenarioFrame(color="#FF0033", effect="solid", brightness=1.0, speed=0.0)
CANCELLED_AMBER = ScenarioFrame(color="#FF6D00", effect="solid", brightness=1.0, speed=0.0)
ACKED_GREEN = ScenarioFrame(color="#00FF4C", effect="solid", brightness=ACKED_BRIGHTNESS, speed=0.0)


def step_at(at_ms: int) -> ScenarioStep:
    for step in DOCUMENT.steps:
        if step.at_ms == at_ms:
            return step
    raise AssertionError(f"no step at {at_ms}")


def key0_frames() -> list[ScenarioFrame]:
    return [step.banks[0].keys[0].frame for step in DOCUMENT.steps]


# -- document shape -----------------------------------------------------------------


def test_document_is_versioned_and_bounded() -> None:
    assert DOCUMENT.schema_id == SCHEMA_ID == "ghost-deck-demo/2"
    assert DOCUMENT.protocol_version == PROTOCOL_VERSION
    assert DOCUMENT.device == "Codex Micro"
    assert DOCUMENT.title == "Ghost Deck demo"
    assert DOCUMENT.keys_per_bank == KEYS_PER_BANK
    assert DOCUMENT.fps_hint == 30
    assert 20_000 <= DOCUMENT.duration_ms <= 30_000
    assert DOCUMENT.steps[0].at_ms == 0
    at_values = [step.at_ms for step in DOCUMENT.steps]
    assert at_values == sorted(at_values)
    assert at_values[-1] < DOCUMENT.duration_ms
    for step in DOCUMENT.steps:
        for bank in step.banks:
            assert len(bank.keys) == KEYS_PER_BANK


# -- exact real LedFrame transitions ---------------------------------------------------


def test_timeline_opens_standby_all_factory_white() -> None:
    step = step_at(0)
    assert step.link_state is LinkState.STANDBY
    assert step.revision is None
    assert [key.frame for key in step.banks[0].keys] == [FACTORY_WHITE] * KEYS_PER_BANK


def test_explicit_startup_link_down_is_all_amber_breath() -> None:
    step = step_at(1200)
    assert step.link_state is LinkState.DOWN
    assert step.revision is None
    assert [key.frame for key in step.banks[0].keys] == [LINK_DOWN] * KEYS_PER_BANK


def test_connected_empty_board_is_very_dim_breathing_white() -> None:
    step = step_at(2400)
    assert step.link_state is LinkState.LIVE
    assert [key.frame for key in step.banks[0].keys] == [EMPTY] * KEYS_PER_BANK


def test_first_dispatch_lands_idle_white_on_slot_one() -> None:
    step = step_at(4800)
    assert step.banks[0].keys[0].frame == IDLE_WHITE
    assert step.banks[0].keys[0].slot == 1
    assert [key.frame for key in step.banks[0].keys[1:]] == [EMPTY] * (KEYS_PER_BANK - 1)


def test_running_turns_slot_one_pulsing_blue() -> None:
    frame = step_at(6800).banks[0].keys[0].frame
    assert frame == RUNNING_BLUE
    assert frame.effect == "shallow-breath"
    assert frame.speed == RUNNING_BREATH_SPEED == 0.4
    assert frame.brightness == FULL_BRIGHTNESS


def test_outcome_hues_are_exact() -> None:
    step = step_at(16000)
    assert step.banks[0].keys[0].frame == COMPLETED_GREEN
    assert step.banks[0].keys[1].frame == FAILED_RED
    assert step.banks[0].keys[2].frame == CANCELLED_AMBER


def test_acknowledged_terminal_dims_to_the_grace_look() -> None:
    step = step_at(19200)
    assert step.banks[0].keys[0].frame == ACKED_GREEN
    assert ACKED_GREEN.brightness < FULL_BRIGHTNESS


def test_network_loss_overrides_everything_with_amber_breath() -> None:
    step = step_at(26200)
    assert step.link_state is LinkState.DOWN
    assert step.revision is None
    for bank in step.banks:
        assert [key.frame for key in bank.keys] == [LINK_DOWN] * KEYS_PER_BANK


def test_reconnect_restores_the_full_latest_board() -> None:
    step = step_at(28000)
    assert step.link_state is LinkState.LIVE
    frames = [key.frame for key in step.banks[0].keys]
    assert frames[0] == ACKED_GREEN
    assert frames[1] == FAILED_RED
    assert frames[2] == CANCELLED_AMBER
    assert frames[3] == RUNNING_BLUE
    assert frames[4] == RUNNING_BLUE
    assert frames[5] == IDLE_WHITE
    assert step.banks[1].keys[0].frame == RUNNING_BLUE


# -- sticky slots never shift ------------------------------------------------------------


def test_new_sessions_never_move_existing_keys() -> None:
    before = step_at(6800).banks[0].keys[0]
    after = step_at(8800).banks[0].keys[0]
    assert before.slot == after.slot == 1
    assert before.frame == after.frame == RUNNING_BLUE
    # Filling slots 4-7 leaves the first three keys byte-identical.
    fill_before = step_at(19200).banks[0].keys[:3]
    fill_after = step_at(20800).banks[0].keys[:3]
    assert [k.frame for k in fill_before] == [k.frame for k in fill_after]
    assert [k.slot for k in fill_after] == [1, 2, 3]


def test_slots_fill_in_sticky_allocation_order() -> None:
    step = step_at(20800)
    assert [key.slot for key in step.banks[0].keys] == [1, 2, 3, 4, 5, 6]
    assert [key.slot for key in step.banks[1].keys] == [7, 8, 9, 10, 11, 12]
    assert [key.occupied for key in step.banks[1].keys] == [True] + [False] * 5


# -- banks ---------------------------------------------------------------------------------


def test_bank_labels_come_from_the_real_helper() -> None:
    step = step_at(22600)
    assert step.bank == 1
    assert [bank.label for bank in step.banks] == ["Agents 1-6", "Agents 7-12"]
    assert step.dial == "cw"
    press_back = step_at(24400)
    assert press_back.bank == 0
    assert press_back.dial == "press"


def test_user_facing_bank_names_are_one_based() -> None:
    step = step_at(22600)
    assert [bank.display for bank in step.banks] == [
        "Bank 1 \u00b7 Agents 1\u20136",
        "Bank 2 \u00b7 Agents 7\u201312",
    ]
    assert step.caption == "Dial clockwise \u00b7 Bank 2 \u00b7 Agents 7\u201312"
    assert "dial: Bank 2 \u00b7 Agents 7\u201312" in step.events
    press_back = step_at(24400)
    assert "dial: press -> Bank 1 \u00b7 Agents 1\u20136" in press_back.events
    # No zero-based bank number may ever face the user; step.bank stays
    # zero-based for code only.
    for timeline_step in DOCUMENT.steps:
        for text in (timeline_step.caption, *timeline_step.events):
            assert "bank 0" not in text.lower(), text
            assert "(agents" not in text.lower(), text


def test_final_step_states_the_restored_proof() -> None:
    final = DOCUMENT.steps[-1]
    assert final.caption == "Reconnected \u00b7 Bank 1 restored \u00b7 revision 10"
    assert final.link_state is LinkState.LIVE
    assert final.revision == 10
    assert final.bank == 0


def test_link_state_is_never_claimed_live_without_a_snapshot() -> None:
    # Honesty invariant: `standby` and `down` never carry a revision, and a
    # `live` step always does — factory white is never a faked live render.
    for step in DOCUMENT.steps:
        if step.link_state is LinkState.LIVE:
            assert step.revision is not None, step.caption
        else:
            assert step.revision is None, step.caption


def test_single_bank_until_slot_seven_exists() -> None:
    assert len(step_at(19200).banks) == 1
    assert len(step_at(20800).banks) == 2


# -- legend --------------------------------------------------------------------------------


def test_legend_carries_the_real_resolved_frames() -> None:
    entries = {entry.label: entry.frame for entry in DOCUMENT.legend}
    assert [entry.label for entry in DOCUMENT.legend] == [
        "empty",
        "idle",
        "running",
        "completed",
        "failed / timeout",
        "cancelled",
        "link down",
    ]
    assert entries["empty"] == EMPTY
    assert entries["idle"] == IDLE_WHITE
    assert entries["running"] == RUNNING_BLUE
    assert entries["completed"] == COMPLETED_GREEN
    assert entries["failed / timeout"] == FAILED_RED
    assert entries["cancelled"] == CANCELLED_AMBER
    assert entries["link down"] == LINK_DOWN


def test_legend_note_states_the_acknowledged_brightness() -> None:
    assert DOCUMENT.legend_note == "acknowledged terminal dims to 25% brightness"
    assert str(round(ACKED_BRIGHTNESS * 100)) in DOCUMENT.legend_note


# -- press scripts ----------------------------------------------------------------------------


def test_scripted_press_logs_deep_link_and_ack_intent() -> None:
    step = step_at(17600)
    assert step.pressed_key == 0
    deep_link, ack = step.events[-2:]
    assert deep_link == (
        "key 1 (slot 1): deep link "
        "cursor://anysphere.cursor-deeplink/background-agent"
        "?bcId=bc-00000000-0000-4000-8000-000000000001 [simulated]"
    )
    assert ack == "key 1 (slot 1): ack intent uid=demo-uid-01 [simulated]"


def test_press_scripts_cover_standby_empty_and_feed_down_keys() -> None:
    assert step_at(0).banks[0].keys[0].press_lines == ("key 1: press ignored - deck standby",)
    assert step_at(1200).banks[0].keys[0].press_lines == ("key 1: press ignored - feed down",)
    assert step_at(2400).banks[0].keys[3].press_lines == ("key 4 (slot 4): empty - no action",)
    # An occupied non-terminal key navigates but never acks.
    running = step_at(6800).banks[0].keys[0].press_lines
    assert len(running) == 1 and "deep link" in running[0]
    assert not any("ack intent" in line for line in running)


# -- synthetic-only data ----------------------------------------------------------------------


def test_all_identifiers_are_obviously_synthetic() -> None:
    text = scenario_json_bytes(DOCUMENT).decode("ascii")
    for bcid in re.findall(r"bc-[0-9a-fA-F-]{36}", text):
        assert bcid.startswith("bc-00000000-0000-4000-8000-"), bcid
    for uid in re.findall(r"uid=([^\s\"]+)", text):
        assert uid.startswith("demo-uid-"), uid
    for url in re.findall(r"https?://[^\s\"]+", text):
        assert url.startswith("https://example.invalid/"), url


# -- determinism --------------------------------------------------------------------------------


def test_generation_is_byte_deterministic() -> None:
    first = scenario_json_bytes(build_scenario())
    second = scenario_json_bytes(build_scenario())
    assert first == second
    assert scenario_js_bytes(build_scenario()) == scenario_js_bytes(build_scenario())


def test_document_round_trips_through_its_own_json() -> None:
    payload = json.loads(scenario_json_bytes(DOCUMENT))
    assert ScenarioDocument.model_validate(payload) == DOCUMENT


def test_committed_demo_files_match_the_generator() -> None:
    """The committed scenario files are exactly what the generator emits."""
    assert (DEMO_DIR / "scenario.json").read_bytes() == scenario_json_bytes(DOCUMENT)
    assert (DEMO_DIR / "scenario.js").read_bytes() == scenario_js_bytes(DOCUMENT)


def test_scenario_js_embeds_the_identical_json() -> None:
    js = scenario_js_bytes(DOCUMENT).decode("ascii")
    _, _, assignment = js.partition("window.GHOST_DECK_SCENARIO = ")
    embedded = json.loads(assignment.rstrip().removesuffix(";"))
    assert embedded == json.loads(scenario_json_bytes(DOCUMENT))
