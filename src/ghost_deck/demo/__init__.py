"""Deterministic Codex Micro simulator: scenario generation and video export.

This subpackage is development tooling for the ``demo/`` monitor page. It has
two halves:

- :mod:`ghost_deck.demo.scenario` builds a fully resolved, versioned scenario
  document by running scripted synthetic sessions through the *real* server
  models (:class:`ghost_deck.snapshot.Snapshot`, ``SlotView``) and the *real*
  board renderer (:func:`ghost_deck.mac.board.render_board`). The browser page
  only ever displays already-resolved LED frames — it never re-derives
  status, colour, or bank logic.
- :mod:`ghost_deck.demo.export` drives a locally installed Chromium/Chrome
  headlessly over the demo page, captures fixed-timestep frames, and encodes
  the MP4/GIF artifacts with ffmpeg.

Every session in the scenario is obviously synthetic (``demo-uid-NN``,
all-zero ``bc-`` ids, ``example.invalid`` repository URLs). Nothing here
touches the Ghost Deck runtime, the registry, or the network.
"""
