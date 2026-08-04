"""CLI smoke: read registry, reconcile temp DB, print sanitized JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import REGISTRY_FIXTURE

from ghost_deck.cli import main


def test_snapshot_command_prints_sanitized_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "deck.sqlite3"

    exit_code = main(["snapshot", "--registry", str(REGISTRY_FIXTURE), "--state", str(state)])

    assert exit_code == 0
    payload = capsys.readouterr().out
    snapshot = json.loads(payload)
    assert snapshot["protocol_version"] == 1
    assert snapshot["revision"] == 1
    assert [slot["slot"] for slot in snapshot["slots"]] == [1, 2, 3, 4]
    assert snapshot["health"]["registry"] == "ok"
    assert snapshot["health"]["flagged_handles"] == ["corrupt-entry", "mystery-status-record"]
    assert "EXAMPLE-PROMPT-PREFIX" not in payload
    assert "/home/example" not in payload


def test_second_invocation_is_a_noop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "deck.sqlite3"
    args = ["snapshot", "--registry", str(REGISTRY_FIXTURE), "--state", str(state)]

    main(args)
    first = json.loads(capsys.readouterr().out)
    main(args)
    second = json.loads(capsys.readouterr().out)

    assert second["revision"] == first["revision"]
    assert second["slots"] == first["slots"]


def test_missing_registry_still_prints_degraded_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "snapshot",
            "--registry",
            str(tmp_path / "absent.json"),
            "--state",
            str(tmp_path / "deck.sqlite3"),
        ]
    )

    assert exit_code == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["health"]["registry"] == "missing"
    assert snapshot["slots"] == []


def test_state_under_hermes_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    forbidden = tmp_path / ".hermes" / "state" / "deck.sqlite3"

    exit_code = main(["snapshot", "--registry", str(REGISTRY_FIXTURE), "--state", str(forbidden)])

    assert exit_code == 2
    assert "refusing" in capsys.readouterr().err
    assert not forbidden.exists()
