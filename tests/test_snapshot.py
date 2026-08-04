"""Snapshot contract: shape, ordering, consistency, airtight sanitization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import REGISTRY_FIXTURE, make_record, ok_read

from ghost_deck.domain import PROTOCOL_VERSION, DeckStatus, RegistryHealth
from ghost_deck.lifecycle import acknowledge, sweep
from ghost_deck.reconcile import reconcile
from ghost_deck.registry import load_registry
from ghost_deck.snapshot import build_snapshot, repo_display_name, safe_http_url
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

    # The source task field is clipped prompt text; it is never even ingested.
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


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.com/example/demo-repo",
        "https://example.com/repo.git?token=SECRET",
        "https://TOKEN@example.com",
        "https://:secret@example.com/repo",
        "https://example.com/repo#fragment",
        "https://[invalid",
        "https://",
        "not a url",
        "ftp://example.com/repo",
        "file:///home/example/projects/demo-repo",
        "cursor://anysphere.cursor-deeplink/background-agent?bcId=bc-1",
    ],
)
def test_unsafe_urls_are_rejected_outright(url: str) -> None:
    assert safe_http_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/demo-repo",
        "https://cursor.com/agents/bc-00000000-0000-4000-8000-000000000002",
        "http://internal-host:8080/team/demo-repo",
    ],
)
def test_ordinary_urls_pass_through_unchanged(url: str) -> None:
    assert safe_http_url(url) == url


def test_unsafe_urls_are_never_mined_for_repo_names() -> None:
    assert repo_display_name(None, "https://user:secret@example.com/example/demo-repo") is None
    assert repo_display_name(None, "https://example.com/demo-repo.git?token=SECRET") is None
    assert repo_display_name(None, "https://TOKEN@example.com") is None
    # ...but a safe fallback source is still used.
    assert (
        repo_display_name(
            "/home/example/projects/demo-repo", "https://example.com/other.git?token=SECRET"
        )
        == "demo-repo"
    )


def test_credential_bearing_urls_never_reach_the_snapshot(store: DeckStore) -> None:
    record = make_record(
        "leaky",
        DeckStatus.RUNNING,
        repo="/home/example/projects/demo-repo",
        repo_url="https://user:secret@example.com/example/demo-repo.git?token=QUERYSECRET",
        agents_ui_url="https://APITOKEN@cursor.com/agents/bc-1",
    )
    reconcile(store, ok_read(record), now=T0)

    payload = build_snapshot(store, now=T0 + 1).model_dump_json()
    view = build_snapshot(store, now=T0 + 1).slots[0]

    assert view.repo_url is None
    assert view.agents_ui_url is None
    assert view.repo_name == "demo-repo"  # from the local basename, not the URL
    assert "secret" not in payload
    assert "QUERYSECRET" not in payload
    assert "APITOKEN" not in payload


def test_snapshot_revision_and_rows_come_from_one_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer committing mid-read must not produce revision N with N+1 rows."""
    db_path = tmp_path / "deck.sqlite3"
    with DeckStore.open(db_path) as writer, DeckStore.open(db_path) as reader:
        reconcile(writer, ok_read(make_record("a", DeckStatus.RUNNING)), now=T0)

        original_meta = reader._meta
        fired = False

        def meta_then_concurrent_commit(key: str) -> str:
            nonlocal fired
            value = original_meta(key)
            if not fired:
                fired = True
                reconcile(
                    writer,
                    ok_read(
                        make_record("a", DeckStatus.RUNNING),
                        make_record("b", DeckStatus.RUNNING),
                    ),
                    now=T0 + 1,
                )
            return value

        monkeypatch.setattr(reader, "_meta", meta_then_concurrent_commit)
        snapshot = build_snapshot(reader, now=T0 + 2)

        assert fired, "the interleaved writer never ran"
        # Revision 1 content: exactly session "a". Seeing "b" here would mean
        # rows came from the writer's later commit than the revision did.
        assert snapshot.revision == 1
        assert [view.handle for view in snapshot.slots] == ["a"]

        # After the read transaction ends, the new commit is fully visible.
        after = build_snapshot(reader, now=T0 + 3)
        assert after.revision == 2
        assert [view.handle for view in after.slots] == ["a", "b"]
