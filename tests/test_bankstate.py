"""Persisted bank index: roundtrip, corruption tolerance, private modes."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from ghost_deck.mac.bankstate import BankStore, default_bank_state_path


def test_roundtrip(tmp_path: Path) -> None:
    store = BankStore(tmp_path / "state" / "mac-bank.json")
    assert store.load() == 0  # missing file
    store.save(3)
    assert store.load() == 3
    store.save(0)
    assert store.load() == 0


def test_created_directory_and_file_are_private(tmp_path: Path) -> None:
    path = tmp_path / "state" / "mac-bank.json"
    BankStore(path).save(1)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_preexisting_parent_directory_is_never_chmodded(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    BankStore(shared / "mac-bank.json").save(2)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755


@pytest.mark.parametrize(
    "contents",
    [
        "not json",
        "[]",
        '{"bank": "three"}',
        '{"bank": -1}',
        '{"bank": true}',
        '{"other": 3}',
        "",
    ],
)
def test_implausible_contents_load_as_bank_zero(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "mac-bank.json"
    path.write_text(contents, "utf-8")
    assert BankStore(path).load() == 0


def test_save_failure_is_survived(tmp_path: Path) -> None:
    read_only = tmp_path / "ro"
    read_only.mkdir()
    read_only.chmod(0o500)
    store = BankStore(read_only / "sub" / "mac-bank.json")
    store.save(4)  # must not raise
    assert store.load() == 0


def test_save_is_atomic_replace(tmp_path: Path) -> None:
    path = tmp_path / "mac-bank.json"
    store = BankStore(path)
    store.save(1)
    store.save(2)
    assert json.loads(path.read_text("utf-8")) == {"bank": 2}
    assert not path.with_name(path.name + ".tmp").exists()


def test_default_path_is_under_xdg_state_never_hermes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert default_bank_state_path() == tmp_path / "xdg" / "ghost-deck" / "mac-bank.json"
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    resolved = default_bank_state_path()
    assert resolved == tmp_path / ".local" / "state" / "ghost-deck" / "mac-bank.json"
    assert ".hermes" not in resolved.parts
