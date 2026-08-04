# Ghost Deck

A physical dashboard for Cursor sessions dispatched through Ghost/Hermes, projected onto the six translucent Agent Keys of the Work Louder/OpenAI Codex Micro.

Ghost Deck is a standalone companion. It does not modify `ghost_cursor` or Hermes core.

## Status

Design approved. Feasibility verified on a Codex Micro running firmware v0.6.1 over USB:

- Cursor `bcId` deep links select the exact session in the native Cursor Agents Window.
- FreeMicro can read Agent Keys and the top-left dial while Work Louder Input keeps Layer 2 mappings active.
- Per-Agent-Key status lighting, Wispr hold, Send, command keys, and USB reconnect coexist.

Production implementation is in progress.

## Design

The canonical design specification is maintained in Notion under Design Docs & Plans. The governing invariants are duplicated in `AGENTS.md` so implementation cannot drift from them.
