"""Registry adapter: narrow extraction, visibility, health, read-only-ness."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import REGISTRY_FIXTURE

from ghost_deck.domain import DeckStatus, RegistryHealth
from ghost_deck.registry import RegistryRecord, load_registry


def test_only_dispatch_visible_records_surface() -> None:
    read = load_registry(REGISTRY_FIXTURE)

    assert read.health is RegistryHealth.OK
    assert {record.handle for record in read.records} == {
        "Fix demo webhook retries",
        "Ship demo feature",
        "Cancel demo chore",
        "Time out demo probe",
    }


def test_bare_shells_and_runless_failures_are_invisible() -> None:
    read = load_registry(REGISTRY_FIXTURE)
    handles = {record.handle for record in read.records}

    # created shells with no run, and a failure that never dispatched a run
    assert "cozy-granite-otter" not in handles
    assert "breezy-silver-cougar" not in handles
    assert "failed-before-first-run" not in handles
    # ...and none of them are flagged: they are normal, just not visible.
    assert "cozy-granite-otter" not in read.flagged_handles
    assert "failed-before-first-run" not in read.flagged_handles


def test_unknown_status_and_corrupt_entry_flagged_not_guessed() -> None:
    read = load_registry(REGISTRY_FIXTURE)

    assert read.flagged_handles == ("corrupt-entry", "mystery-status-record")
    assert "mystery-status-record" not in {record.handle for record in read.records}


def test_narrow_fields_extracted_exactly() -> None:
    read = load_registry(REGISTRY_FIXTURE)
    by_handle = {record.handle: record for record in read.records}

    running = by_handle["Fix demo webhook retries"]
    assert running.status is DeckStatus.RUNNING
    assert running.source_status == "running"
    assert running.cursor_session_id == "bc-00000000-0000-4000-8000-000000000001"
    assert running.latest_run_id == "run-00000000-0000-4000-8000-0000000000a1"
    assert running.updated_at == 1785000300.5
    assert running.repo == "/home/example/projects/demo-repo"
    assert running.repo_url == "https://github.com/example/demo-repo"
    assert running.runtime == "local"
    assert running.agents_ui_url is None

    completed = by_handle["Ship demo feature"]
    assert completed.status is DeckStatus.COMPLETED
    assert completed.agents_ui_url is not None
    # Unknown optional fields are tolerated but never carried along.
    assert "session_key" not in completed.model_dump()
    assert "subscribers" not in completed.model_dump()


def test_clipped_prompt_task_is_ignored_at_the_boundary() -> None:
    # Every dispatch-visible fixture entry carries a source ``task`` field
    # (clipped dispatch-prompt text); none of it may survive parsing.
    read = load_registry(REGISTRY_FIXTURE)

    assert "task" not in RegistryRecord.model_fields
    dumped = json.dumps([record.model_dump() for record in read.records])
    assert "task" not in dumped
    assert "EXAMPLE-PROMPT-PREFIX" not in dumped


def test_created_with_run_normalizes_to_idle(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                "resumable": {
                    "status": "created",
                    "latest_run_id": "run-00000000-0000-4000-8000-0000000000ff",
                    "updated_at": 1785000000.0,
                }
            }
        )
    )

    read = load_registry(path)
    assert read.health is RegistryHealth.OK
    assert len(read.records) == 1
    assert read.records[0].status is DeckStatus.IDLE


def test_empty_latest_run_id_is_invisible(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"h": {"status": "running", "latest_run_id": ""}}))

    read = load_registry(path)
    assert read.records == ()
    assert read.flagged_handles == ()


def test_missing_file_reports_missing() -> None:
    read = load_registry(Path("/nonexistent/ghost_cursor_handles.json"))
    assert read.health is RegistryHealth.MISSING
    assert read.records == ()


def test_malformed_json_reports_malformed(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text("{not json")

    read = load_registry(path)
    assert read.health is RegistryHealth.MALFORMED
    assert read.records == ()


def test_top_level_non_object_reports_malformed(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(["not", "a", "mapping"]))

    read = load_registry(path)
    assert read.health is RegistryHealth.MALFORMED
    assert read.records == ()


def test_source_file_is_never_mutated(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    original = REGISTRY_FIXTURE.read_bytes()
    path.write_bytes(original)

    load_registry(path)

    assert path.read_bytes() == original
