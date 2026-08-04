"""Pure Agent-Key board renderer: snapshot + bank + link state → six frames.

Everything here is a pure function over the server's own snapshot models —
no I/O, no clock, no hardware. That is what makes the exact LED contract
assertable in unit tests and what keeps the hardware adapter dumb: it only
ever paints whatever six frames this module last produced.

Colour/effect semantics (colours are the verified Codex Micro factory values,
effects are firmware effect names in FreeMicro's vocabulary):

==============================  ============================================
Board state                     Frame
==============================  ============================================
empty slot                      white ``shallow-breath``, very dim
assigned idle                   solid white, full brightness
running                         ``#304FFE`` blue ``shallow-breath``, full
completed, unread               solid ``#00FF4C`` green
failed/timeout, unread          solid ``#FF0033`` red
cancelled, unread               solid ``#FF6D00`` amber
acknowledged terminal (grace)   same hue, dimmed
feed down (stale/auth/protocol) all six synchronized amber ``shallow-breath``
==============================  ============================================

Needs-input is never inferred — the server's six deterministic statuses are
the whole vocabulary. Only the six Agent Keys are ever addressed; backlight
and underglow do not exist in this renderer.

Brightness choices, documented per the design brief: empty slots breathe at
``0.10`` — bright enough to read as "this key exists", conservative enough
not to compete with assigned slots. Acknowledged terminal slots dim to
``0.25`` of their hue so read-but-not-yet-released outcomes stay glanceable
without shouting. Running slots breathe at full brightness with the vendor's
selected-thread cadence (``0.4``) so an in-flight session reads as visibly
active, clearly distinct from the calmer empty/link-down breath (``0.25``).

Banks are client-local views over the 1-based global slot space, six slots
per bank: bank 0 shows slots 1–6, bank 1 shows slots 7–12, and so on. Global
slot assignments are sticky on the server; a slot's key position within its
bank never shifts because of other slots appearing or disappearing.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from ..domain import DeckStatus, is_terminal
from ..snapshot import SlotView, Snapshot

#: Number of physical Agent Keys, and therefore of slots per bank.
KEYS_PER_BANK = 6

#: Verified Codex Micro factory colours (see the FreeMicro protocol notes).
COLOR_WHITE = 0xFFFFFF
COLOR_RUNNING = 0x304FFE
COLOR_COMPLETED = 0x00FF4C
COLOR_FAILURE = 0xFF0033
COLOR_CANCELLED = 0xFF6D00
#: The link-down overlay reuses amber deliberately: it is an attention state,
#: but breathing distinguishes it from any solid per-slot status.
COLOR_LINK_DOWN = COLOR_CANCELLED

FULL_BRIGHTNESS = 1.0
#: Conservative "this key exists but is empty" glow. See the module docstring.
EMPTY_BRIGHTNESS = 0.10
#: Acknowledged terminal sessions during the release grace window.
ACKED_BRIGHTNESS = 0.25
#: One shared calm breath cadence for empty keys and the link-down overlay.
BREATH_SPEED = 0.25
#: Running sessions breathe at the vendor's own selected-thread cadence (0.4)
#: so an in-flight session pulses visibly faster than the calm 0.25 breath.
RUNNING_BREATH_SPEED = 0.4


class LedEffect(StrEnum):
    """The only firmware effects this client ever emits."""

    SOLID = "solid"
    SHALLOW_BREATH = "shallow-breath"


class LedFrame(BaseModel):
    """One Agent Key's target look. Frozen, comparable, hashable."""

    model_config = ConfigDict(frozen=True)

    color: int
    effect: LedEffect
    brightness: float
    speed: float


#: An unassigned slot: very dim breathing white.
EMPTY_FRAME = LedFrame(
    color=COLOR_WHITE,
    effect=LedEffect.SHALLOW_BREATH,
    brightness=EMPTY_BRIGHTNESS,
    speed=BREATH_SPEED,
)

#: Feed disconnected/stale/unauthorized while the client is alive: the whole
#: board breathes amber in sync so stale state can never pass as healthy.
LINK_DOWN_FRAME = LedFrame(
    color=COLOR_LINK_DOWN,
    effect=LedEffect.SHALLOW_BREATH,
    brightness=FULL_BRIGHTNESS,
    speed=BREATH_SPEED,
)

#: The factory-like idle look the hardware adapter restores on exit.
FACTORY_WHITE_FRAME = LedFrame(
    color=COLOR_WHITE,
    effect=LedEffect.SOLID,
    brightness=FULL_BRIGHTNESS,
    speed=0.0,
)

_TERMINAL_COLOR: dict[DeckStatus, int] = {
    DeckStatus.COMPLETED: COLOR_COMPLETED,
    DeckStatus.FAILED: COLOR_FAILURE,
    DeckStatus.TIMEOUT: COLOR_FAILURE,
    DeckStatus.CANCELLED: COLOR_CANCELLED,
}


def slot_frame(view: SlotView) -> LedFrame:
    """The frame for one occupied slot. Status decides the hue; ``unread``
    only modulates terminal states (unread full, acknowledged dimmed)."""
    if view.status is DeckStatus.RUNNING:
        return LedFrame(
            color=COLOR_RUNNING,
            effect=LedEffect.SHALLOW_BREATH,
            brightness=FULL_BRIGHTNESS,
            speed=RUNNING_BREATH_SPEED,
        )
    if is_terminal(view.status):
        return LedFrame(
            color=_TERMINAL_COLOR[view.status],
            effect=LedEffect.SOLID,
            brightness=FULL_BRIGHTNESS if view.unread else ACKED_BRIGHTNESS,
            speed=0.0,
        )
    # Assigned idle: brighter solid white, clearly distinct from the very dim
    # breathing empty look.
    return LedFrame(
        color=COLOR_WHITE,
        effect=LedEffect.SOLID,
        brightness=FULL_BRIGHTNESS,
        speed=0.0,
    )


def bank_count(snapshot: Snapshot | None) -> int:
    """How many banks exist. An empty dashboard still has one bank."""
    if snapshot is None or not snapshot.slots:
        return 1
    highest = max(view.slot for view in snapshot.slots)
    return (highest - 1) // KEYS_PER_BANK + 1


def clamp_bank(bank: int, snapshot: Snapshot | None) -> int:
    """``bank`` limited to the banks that currently exist (and to >= 0)."""
    return min(max(bank, 0), bank_count(snapshot) - 1)


def bank_slot(bank: int, key_index: int) -> int:
    """The 1-based global slot behind ``key_index`` (0-5) in ``bank``."""
    return bank * KEYS_PER_BANK + key_index + 1


def bank_label(bank: int) -> str:
    """Human label for logs: bank 0 is ``Agents 1-6``, bank 1 ``Agents 7-12``."""
    first = bank * KEYS_PER_BANK + 1
    return f"Agents {first}-{first + KEYS_PER_BANK - 1}"


def slot_view_at(snapshot: Snapshot | None, slot: int) -> SlotView | None:
    """The active slot view occupying global ``slot``, if any."""
    if snapshot is None:
        return None
    for view in snapshot.slots:
        if view.slot == slot:
            return view
    return None


def render_board(snapshot: Snapshot | None, bank: int, link_up: bool) -> tuple[LedFrame, ...]:
    """Exactly six typed LED frames for the current bank.

    Pure: the same inputs always produce the same frames. A feed that is not
    live renders the synchronized amber overlay regardless of any cached
    snapshot — stale state is never presented as healthy. ``snapshot=None``
    with a nominally live link is treated the same way, because there is
    nothing authoritative to render.
    """
    if not link_up or snapshot is None:
        return (LINK_DOWN_FRAME,) * KEYS_PER_BANK
    by_slot = {view.slot: view for view in snapshot.slots}
    return tuple(
        slot_frame(view) if (view := by_slot.get(bank_slot(bank, key))) is not None else EMPTY_FRAME
        for key in range(KEYS_PER_BANK)
    )
