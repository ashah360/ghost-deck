"""Token file lifecycle (0700/0600, repair, no parent chmod) and bearer matching."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from ghost_deck.auth import (
    TokenFileError,
    default_token_path,
    ensure_token,
    read_token,
    token_matches,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_first_startup_generates_private_token(tmp_path: Path) -> None:
    path = tmp_path / "config" / "token"

    token = ensure_token(path)

    # 32 random bytes, url-safe encoded: 43 characters, no whitespace.
    assert len(token) >= 43
    assert token == token.strip()
    assert _mode(path.parent) == 0o700
    assert _mode(path) == 0o600
    assert path.read_text("utf-8").strip() == token


def test_existing_token_is_stable_across_startups(tmp_path: Path) -> None:
    path = tmp_path / "config" / "token"

    first = ensure_token(path)
    second = ensure_token(path)

    assert first == second


def test_operator_supplied_token_file_is_read_verbatim(tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text("ops-chosen-token\n", "utf-8")

    assert ensure_token(path) == "ops-chosen-token"


def test_loose_token_file_is_repaired_to_0600(tmp_path: Path) -> None:
    path = tmp_path / "config" / "token"
    ensure_token(path)
    path.chmod(0o644)

    ensure_token(path)

    assert _mode(path) == 0o600


def test_preexisting_parent_directory_is_never_chmodded(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o755)

    ensure_token(parent / "token")

    assert _mode(parent) == 0o755  # only the app-owned file was tightened
    assert _mode(parent / "token") == 0o600


def test_empty_token_file_is_rejected_actionably(tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text("   \n", "utf-8")

    with pytest.raises(TokenFileError, match="delete it"):
        ensure_token(path)


@pytest.mark.parametrize(
    "content",
    [
        "two words\n",  # interior whitespace
        "line1\nline2\n",  # multiline
        "tab\there\n",  # control character (tab)
        "bell\x07token\n",  # control character
        "token!with#punct\n",  # header-unsafe punctuation
        "caf\u00e9-token\n",  # non-ASCII
    ],
)
def test_non_urlsafe_operator_token_is_rejected_actionably(tmp_path: Path, content: str) -> None:
    path = tmp_path / "token"
    path.write_text(content, "utf-8")

    with pytest.raises(TokenFileError, match="URL-safe"):
        ensure_token(path)


def test_generated_token_always_passes_validation(tmp_path: Path) -> None:
    path = tmp_path / "config" / "token"
    token = ensure_token(path)
    # Re-reading applies the operator-token validation to the generated value.
    assert ensure_token(path) == token


def test_default_token_path_is_outside_hermes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    path = default_token_path()
    assert ".hermes" not in path.parts
    assert path.parts[-2:] == ("ghost-deck", "token")


def test_default_token_path_honors_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert default_token_path() == tmp_path / "xdg" / "ghost-deck" / "token"


def test_read_token_loads_an_existing_token_without_mutating(tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text("copied-from-server\n", "utf-8")
    path.chmod(0o644)

    assert read_token(path) == "copied-from-server"
    assert _mode(path) == 0o644  # a pure read: no chmod, no rewrite


def test_read_token_never_creates_a_token(tmp_path: Path) -> None:
    path = tmp_path / "missing" / "token"

    with pytest.raises(TokenFileError, match="copy the server's token file"):
        read_token(path)

    assert not path.exists()


@pytest.mark.parametrize("content", ["", "  \n", "two words\n", "line1\nline2\n"])
def test_read_token_rejects_unusable_contents(tmp_path: Path, content: str) -> None:
    path = tmp_path / "token"
    path.write_text(content, "utf-8")

    with pytest.raises(TokenFileError):
        read_token(path)


def test_token_matches_accepts_exact_bearer_only() -> None:
    token = "correct-horse-battery"

    assert token_matches(f"Bearer {token}", token)
    assert token_matches(f"bearer {token}", token)  # scheme is case-insensitive
    assert token_matches(f"Bearer   {token}", token)  # extra whitespace tolerated

    for bad in (
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Basic {token}",
        f"Bearer {token}x",
        f"Bearer x{token}",
        f"Bearer {token} extra",
        token,  # bare token without scheme
    ):
        assert not token_matches(bad, token)
