"""Unit template: restart semantics, explicit quoted paths, zero Hermes coupling."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from ghost_deck.cli import main
from ghost_deck.systemd import (
    default_unit_install_path,
    quote_argument,
    render_unit,
    unit_template,
)


def _render() -> str:
    return render_unit(
        executable=Path("/opt/deck/bin/ghost-deck"),
        registry=Path("/home/user/.hermes/state/ghost_cursor_handles.json"),
        state=Path("/home/user/.local/share/ghost-deck/deck.sqlite3"),
        token_file=Path("/home/user/.config/ghost-deck/token"),
        port=8642,
    )


def _directives(unit: str) -> list[tuple[str, str]]:
    """(key, value) pairs of real directive lines; comments and sections skipped."""
    pairs: list[tuple[str, str]] = []
    for line in unit.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "[")):
            continue
        key, _, value = stripped.partition("=")
        pairs.append((key, value))
    return pairs


def test_rendered_unit_uses_explicit_paths_and_no_placeholders() -> None:
    unit = _render()

    assert "${" not in unit  # every placeholder substituted
    assert (
        "ExecStart=/opt/deck/bin/ghost-deck serve"
        " --registry /home/user/.hermes/state/ghost_cursor_handles.json"
        " --state /home/user/.local/share/ghost-deck/deck.sqlite3"
        " --token-file /home/user/.config/ghost-deck/token"
        " --port 8642"
    ) in unit


def test_unit_restart_semantics() -> None:
    directives = dict(_directives(_render()))

    assert directives["Restart"] == "on-failure"
    assert 1 <= int(directives["RestartSec"]) <= 30  # sane, not thrashing


def test_unit_has_no_dependency_on_hermes_gateway_or_any_unit() -> None:
    unit = _render()
    directives = _directives(unit)

    keys = {key for key, _ in directives}
    # No ordering/requirement coupling at all: the sidecar starts, restarts,
    # and keeps serving independently of the gateway's lifecycle. (ExecStart
    # naming the read-only registry *path* under ~/.hermes is data, not a
    # unit dependency.)
    dependency_keys = {"After", "Before", "Requires", "Requisite", "Wants", "BindsTo", "PartOf"}
    assert keys.isdisjoint(dependency_keys)
    assert "hermes-gateway" not in unit
    assert "hermes.service" not in unit


def test_quote_leaves_ordinary_paths_unchanged() -> None:
    assert quote_argument("/usr/local/bin/ghost-deck") == "/usr/local/bin/ghost-deck"
    assert (
        quote_argument("/home/user/.local/share/ghost-deck/deck.sqlite3")
        == "/home/user/.local/share/ghost-deck/deck.sqlite3"
    )


def test_quote_wraps_paths_with_spaces() -> None:
    assert quote_argument("/home/A User/bin/ghost-deck") == '"/home/A User/bin/ghost-deck"'


def test_quote_escapes_percent_specifiers() -> None:
    # %h etc. are systemd specifiers; a literal percent must double.
    assert quote_argument("/data/100%/deck.sqlite3") == "/data/100%%/deck.sqlite3"
    assert quote_argument("/data/%h/deck.sqlite3") == "/data/%%h/deck.sqlite3"


def test_quote_escapes_quotes_and_backslashes() -> None:
    assert quote_argument('/odd/pa"th\\dir') == '"/odd/pa\\"th\\\\dir"'


def test_quote_escapes_dollar_expansion() -> None:
    assert quote_argument("/data/$HOME-ish") == '"/data/$$HOME-ish"'


@pytest.mark.parametrize("bad", ["/tmp/evil\npath", "/tmp/evil\rpath", "/tmp/evil\x00path"])
def test_quote_rejects_nul_and_newline(bad: str) -> None:
    with pytest.raises(ValueError, match="NUL or newline"):
        quote_argument(bad)


def test_rendered_unit_quotes_paths_with_spaces() -> None:
    unit = render_unit(
        executable=Path("/home/A User/bin/ghost-deck"),
        registry=Path("/home/A User/.hermes/state/ghost_cursor_handles.json"),
        state=Path("/home/A User/state/deck.sqlite3"),
        token_file=Path("/home/A User/token"),
        port=8642,
    )

    assert (
        'ExecStart="/home/A User/bin/ghost-deck" serve'
        ' --registry "/home/A User/.hermes/state/ghost_cursor_handles.json"'
        ' --state "/home/A User/state/deck.sqlite3"'
        ' --token-file "/home/A User/token"'
        " --port 8642"
    ) in unit


def test_rendered_unit_escapes_percent_in_paths() -> None:
    unit = render_unit(
        executable=Path("/opt/deck/bin/ghost-deck"),
        registry=Path("/data/registry.json"),
        state=Path("/data/100%/deck.sqlite3"),
        token_file=Path("/data/token"),
        port=8642,
    )

    assert "--state /data/100%%/deck.sqlite3" in unit


def test_rendered_unit_rejects_newline_paths() -> None:
    with pytest.raises(ValueError, match="NUL or newline"):
        render_unit(
            executable=Path("/opt/deck/bin/ghost-deck"),
            registry=Path("/data/evil\nregistry.json"),
            state=Path("/data/deck.sqlite3"),
            token_file=Path("/data/token"),
            port=8642,
        )


def test_rendered_unit_verifies_with_systemd_analyze(tmp_path: Path) -> None:
    """Verify a rendered unit with awkward paths using real systemd, if present."""
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze not available")

    # Skip environments where verify itself is non-functional (containers
    # without systemd plumbing) by checking a trivial control unit first.
    control = tmp_path / "control.service"
    control.write_text("[Unit]\nDescription=control\n[Service]\nExecStart=/bin/true\n", "utf-8")
    probe = subprocess.run(
        [analyze, "verify", "--man=no", str(control)], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip(f"systemd-analyze verify not functional here: {probe.stderr}")

    executable = tmp_path / "A User" / "bin" / "ghost-deck"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", "utf-8")
    executable.chmod(0o755)
    unit_path = tmp_path / "ghost-deck.service"
    unit_path.write_text(
        render_unit(
            executable=executable,
            registry=tmp_path / "has space" / "registry.json",
            state=tmp_path / "100%" / "deck.sqlite3",
            token_file=tmp_path / "tok en",
            port=8642,
        ),
        "utf-8",
    )

    result = subprocess.run(
        [analyze, "verify", "--man=no", str(unit_path)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_template_placeholders_are_exactly_the_render_arguments() -> None:
    template = unit_template()
    for placeholder in ("${executable}", "${registry}", "${state}", "${token_file}", "${port}"):
        assert placeholder in template


def test_default_unit_install_path_is_user_systemd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    expected = tmp_path / ".config" / "systemd" / "user" / "ghost-deck.service"
    assert default_unit_install_path() == expected


def test_install_server_dry_run_renders_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    exit_code = main(
        [
            "install-server",
            "--dry-run",
            "--executable",
            "/usr/local/bin/ghost-deck",
            "--registry",
            "/data/registry.json",
            "--state",
            "/data/state/deck.sqlite3",
            "--token-file",
            "/data/token",
            "--port",
            "9000",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    # stdout is the unit itself, redirectable straight into a file.
    assert (
        "ExecStart=/usr/local/bin/ghost-deck serve --registry /data/registry.json"
        " --state /data/state/deck.sqlite3 --token-file /data/token --port 9000"
    ) in captured.out
    assert "Restart=on-failure" in captured.out
    # stderr explains the dry run and the intended install location.
    assert "dry run: nothing was written" in captured.err
    assert str(tmp_path / ".config" / "systemd" / "user" / "ghost-deck.service") in captured.err
    # And truly nothing was written.
    assert not (tmp_path / ".config").exists()


def test_install_server_refuses_to_run_without_dry_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["install-server", "--executable", "/usr/local/bin/ghost-deck"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "never mutates" in captured.err
    assert captured.out == ""
