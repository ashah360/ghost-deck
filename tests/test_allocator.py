"""Sticky allocator: lowest empty slot, holes fill, nothing shifts."""

from __future__ import annotations

from ghost_deck.allocator import lowest_empty_slot


def test_empty_board_allocates_slot_one() -> None:
    assert lowest_empty_slot(()) == 1


def test_appends_after_contiguous_occupancy() -> None:
    assert lowest_empty_slot({1, 2, 3}) == 4


def test_fills_lowest_hole_first() -> None:
    assert lowest_empty_slot({1, 3, 4}) == 2
    assert lowest_empty_slot({2, 3}) == 1
    assert lowest_empty_slot({1, 2, 4, 6}) == 3


def test_occupancy_is_never_rewritten() -> None:
    occupied = {1, 3}
    lowest_empty_slot(occupied)
    assert occupied == {1, 3}
