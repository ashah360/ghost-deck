"""serve CLI validation: intervals, ports, hermes guards, token errors."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import REGISTRY_FIXTURE

from ghost_deck.cli import main


@pytest.mark.parametrize("value", ["70000", "-1", "abc", "1.5"])
def test_serve_rejects_invalid_port(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["serve", "--port", value])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "between 1 and 65535" in err
    assert "ephemeral" in err


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--poll-interval", "0"),
        ("--poll-interval", "-1"),
        ("--sweep-interval", "3601"),
        ("--heartbeat-interval", "nan"),
        ("--heartbeat-interval", "soon"),
    ],
)
def test_serve_rejects_invalid_intervals(
    flag: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["serve", flag, value])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert flag in err
    assert "greater than 0" in err


def test_serve_refuses_state_under_hermes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    exit_code = main(
        [
            "serve",
            "--registry",
            str(REGISTRY_FIXTURE),
            "--state",
            str(tmp_path / ".hermes" / "state" / "deck.sqlite3"),
            "--token-file",
            str(tmp_path / "token"),
        ]
    )

    assert exit_code == 2
    assert "refusing to write state under ~/.hermes" in capsys.readouterr().err
    assert not (tmp_path / ".hermes").exists()


def test_serve_refuses_token_file_under_hermes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    exit_code = main(
        [
            "serve",
            "--registry",
            str(REGISTRY_FIXTURE),
            "--state",
            str(tmp_path / "state" / "deck.sqlite3"),
            "--token-file",
            str(tmp_path / ".hermes" / "token"),
        ]
    )

    assert exit_code == 2
    assert "refusing to write the token file under ~/.hermes" in capsys.readouterr().err
    assert not (tmp_path / ".hermes").exists()


def test_serve_reports_unusable_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    token_file = tmp_path / "token"
    token_file.write_text("   \n", "utf-8")

    exit_code = main(
        [
            "serve",
            "--registry",
            str(REGISTRY_FIXTURE),
            "--state",
            str(tmp_path / "state" / "deck.sqlite3"),
            "--token-file",
            str(token_file),
        ]
    )

    assert exit_code == 2
    err = capsys.readouterr().err
    assert "empty" in err
    assert "delete it" in err
