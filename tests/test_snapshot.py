"""Snapshot contract: shape, ordering, and airtight sanitization."""

from __future__ import annotations

import json

from conftest import REGISTRY_FIXTURE, make_record, ok_read

from ghost_deck.domain import PROTOCOL_VERSION, DeckStatus, RegistryHealth
from ghost_deck.lifecycle import acknowledge, sweep
from ghost_deck.reconcile import reconcile
from ghost_deck.registry import load_registry
from ghost_deck.snapshot import build_snapshot, repo_display_name
from ghost_deck.store import DeckStore

T0 = 1_785_000_000.0


def test_snapshot_shape_and_slot_ordering(store: DeckStore) -> None:
    reconcile(
        store,
        ok_read(
            make_record("a", DeckStatus.RUNNING),
            make_record("b", DeckStatus.COMPLETED),
            make_record("c", DeckStatus.RUNNING),
        ),
        now=T0,
    )
    row_b = store.active_by_handle("b")
    assert row_b is not None
    acknowledge(store, row_b.uid, now=T0 + 10)
    sweep(store, now=T0 + 10 + 15 * 60)
    reconcile(
        store,
        ok_read(
            make_record("a", DeckStatus.RUNNING),
            make_record("c", DeckStatus.RUNNING),
            make_record("d", DeckStatus.RUNNING),
        ),
        now=T0 + 2000,
    )

    snapshot = build_snapshot(store, now=T0 + 2001)

    assert snapshot.protocol_version == PROTOCOL_VERSION
    assert snapshot.revision == store.revision()
    assert snapshot.generated_at == T0 + 2001
    assert snapshot.health.registry is RegistryHealth.OK
    assert [view.slot for view in snapshot.slots] == [1, 2, 3]
    assert [view.handle for view in snapshot.slots] == ["a", "d", "c"]


def test_snapshot_surfaces_registry_health(store: DeckStore) -> None:
    reconcile(
        store,
        ok_read(make_record("fine", DeckStatus.RUNNING), flagged=("mystery-status-record",)),
        now=T0,
    )

    snapshot = build_snapshot(store, now=T0 + 1)

    assert snapshot.health.registry is RegistryHealth.OK
    assert snapshot.health.flagged_handles == ("mystery-status-record",)


def test_snapshot_contains_no_prompts_paths_or_raw_payloads(store: DeckStore) -> None:
    reconcile(store, load_registry(REGISTRY_FIXTURE), now=T0)

    payload = build_snapshot(store, now=T0 + 1).model_dump_json()

    # The stored task is the dispatch prompt prefix; it must never leave the DB.
    assert "EXAMPLE-PROMPT-PREFIX" not in payload
    assert '"task"' not in payload
    # Local repo paths are reduced to a bare display name.
    assert "/home/example" not in payload
    assert '"repo_name":"demo-repo"' in payload
    # Unapproved raw plugin fields cannot appear.
    assert "session_key" not in payload
    assert "subscribers" not in payload
    assert "supervision" not in payload

    parsed = json.loads(payload)
    statuses = {slot["status"] for slot in parsed["slots"]}
    assert statuses <= {"idle", "running", "completed", "failed", "timeout", "cancelled"}


def test_snapshot_keeps_navigation_identity(store: DeckStore) -> None:
    reconcile(store, load_registry(REGISTRY_FIXTURE), now=T0)

    snapshot = build_snapshot(store, now=T0 + 1)
    by_handle = {view.handle: view for view in snapshot.slots}

    shipped = by_handle["Ship demo feature"]
    assert shipped.cursor_session_id == "bc-00000000-0000-4000-8000-000000000002"
    assert shipped.latest_run_id == "run-00000000-0000-4000-8000-0000000000a2"
    assert shipped.agents_ui_url is not None
    assert shipped.agents_ui_url.startswith("https://cursor.com/agents")
    assert shipped.repo_url == "https://github.com/example/demo-repo"


def test_non_http_urls_are_dropped(store: DeckStore) -> None:
    record = make_record(
        "odd-urls",
        DeckStatus.RUNNING,
        repo_url="file:///home/example/projects/demo-repo",
        agents_ui_url="cursor://anysphere.cursor-deeplink/background-agent?bcId=bc-1",
    )
    reconcile(store, ok_read(record), now=T0)

    view = build_snapshot(store, now=T0 + 1).slots[0]

    assert view.repo_url is None
    assert view.agents_ui_url is None
    assert view.repo_name == "demo-repo"


def test_repo_display_name_never_exposes_paths() -> None:
    assert repo_display_name("/home/example/projects/demo-repo", None) == "demo-repo"
    assert repo_display_name(None, "https://github.com/example/demo-repo.git") == "demo-repo"
    assert repo_display_name(None, None) is None
    assert repo_display_name("///", None) is None
