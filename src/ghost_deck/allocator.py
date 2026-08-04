"""Pure sticky slot allocation.

Slots are 1-based global positions. Allocation always picks the lowest empty
slot; releasing a slot leaves a hole that only a *later* allocation may fill.
Existing assignments never shift or compact.
"""

from __future__ import annotations

from collections.abc import Iterable


def lowest_empty_slot(occupied: Iterable[int]) -> int:
    """The smallest slot number >= 1 not currently occupied."""
    taken = set(occupied)
    slot = 1
    while slot in taken:
        slot += 1
    return slot
