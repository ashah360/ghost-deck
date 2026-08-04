"""LaunchAgent rendering: exact argv, safe escaping, no secrets, dry-run CLI."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ghost_deck.cli import main
from ghost_deck.launchd import (
    CLIENT_LABEL,
    MENUBAR_LABEL,
    default_agent_path,
    default_log_dir,
    escape_plist_value,
    render_client_plist,
    render_menubar_plist,
)


def render_client(**overrides: Any) -> str:
    arguments: dict[str, Any] = {
        "executable": Path("/opt/deck/bin/ghost-deck"),
        "server_url": "http://127.0.0.1:8642",
        "token_file": Path("/Users/ghost/Library/Application Support/Ghost Deck/server-token"),
        "health_file": Path("/Users/ghost/Library/Application Support/Ghost Deck/health.json"),
        "ssh_destination": "ghost@deck-box",
        "ssh_local_port": 8642,
        "ssh_remote_port": 8642,
        "log_dir": Path("/Users/ghost/Library/Logs/Ghost Deck"),
    }
    arguments.update(overrides)
    return render_client_plist(**arguments)


def render_menubar(**overrides: Any) -> str:
    arguments: dict[str, Any] = {
        "executable": Path("/opt/deck/bin/ghost-deck"),
        "health_file": Path("/Users/ghost/Library/Application Support/Ghost Deck/health.json"),
        "log_dir": Path("/Users/ghost/Library/Logs/Ghost Deck"),
    }
    arguments.update(overrides)
    return render_menubar_plist(**arguments)


def parse(plist: str) -> dict[str, Any]:
    parsed: dict[str, Any] = plistlib.loads(plist.encode("utf-8"))
    return parsed


# -- client agent ------------------------------------------------------------------------


def test_client_program_arguments_are_exact_argv_with_no_shell() -> None:
    parsed = parse(render_client())
    assert parsed["ProgramArguments"] == [
        "/opt/deck/bin/ghost-deck",
        "mac",
        "--server-url",
        "http://127.0.0.1:8642",
        "--token-file",
        "/Users/ghost/Library/Application Support/Ghost Deck/server-token",
        "--health-file",
        "/Users/ghost/Library/Application Support/Ghost Deck/health.json",
        "--ssh-destination",
        "ghost@deck-box",
        "--ssh-local-port",
        "8642",
        "--ssh-remote-port",
        "8642",
    ]
    assert parsed["Label"] == CLIENT_LABEL


def test_client_restarts_only_after_unexpected_exit() -> None:
    parsed = parse(render_client())
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert 1 <= parsed["ThrottleInterval"] <= 60  # reasonable, not thrashing


def test_client_logs_under_the_ghost_deck_log_directory() -> None:
    parsed = parse(render_client())
    assert parsed["StandardOutPath"] == "/Users/ghost/Library/Logs/Ghost Deck/mac.out.log"
    assert parsed["StandardErrorPath"] == "/Users/ghost/Library/Logs/Ghost Deck/mac.err.log"


def test_client_keys_are_exactly_the_contract() -> None:
    assert set(parse(render_client())) == {
        "Label",
        "ProgramArguments",
        "RunAtLoad",
        "KeepAlive",
        "ThrottleInterval",
        "StandardOutPath",
        "StandardErrorPath",
    }


def test_client_plist_carries_no_secret_material() -> None:
    plist = render_client()
    parsed = parse(plist)
    # The token appears only as a file *path*; no bearer value, no Cursor
    # credential, no environment injection of any kind.
    assert "EnvironmentVariables" not in parsed
    values = [parsed["Label"], *parsed["ProgramArguments"]]
    for value in values:
        assert "Bearer" not in value
        assert "cursor" not in value.lower() or value == "--ssh-destination"
    # The only token-related value is the file path argument itself.
    token_values = [value for value in values if "token" in value.lower()]
    assert token_values == [
        "--token-file",
        "/Users/ghost/Library/Application Support/Ghost Deck/server-token",
    ]


# -- menubar agent -----------------------------------------------------------------------


def test_menubar_program_arguments_are_exact_argv() -> None:
    parsed = parse(render_menubar())
    assert parsed["ProgramArguments"] == [
        "/opt/deck/bin/ghost-deck",
        "mac-menubar",
        "--health-file",
        "/Users/ghost/Library/Application Support/Ghost Deck/health.json",
    ]
    assert parsed["Label"] == MENUBAR_LABEL


def test_menubar_restarts_on_crash_but_a_clean_quit_stays_quit() -> None:
    # Quit Menu Bar exits 0; SuccessfulExit=false keeps that action honest
    # (quit stays quit until the next login/bootstrap) while crashes and
    # nonzero exits still restart. Independence from the client comes from
    # being a separate agent, not from unconditional keep-alive.
    parsed = parse(render_menubar())
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}


def test_agents_declare_no_launchd_ordering_between_each_other() -> None:
    for parsed in (parse(render_client()), parse(render_menubar())):
        # No invented ordering: no watch paths, no other-agent references,
        # nothing but its own program and restart policy.
        assert "WatchPaths" not in parsed
        assert "QueueDirectories" not in parsed
    assert MENUBAR_LABEL not in render_client()
    assert CLIENT_LABEL not in render_menubar()


# -- escaping ----------------------------------------------------------------------------


AWKWARD = Path('/Users/A User/100%/logs & "quotes"/<odd>\'s')


def test_awkward_paths_round_trip_through_plist_parsing() -> None:
    parsed = parse(
        render_client(
            executable=AWKWARD / "ghost-deck",
            token_file=AWKWARD / "token",
            health_file=AWKWARD / "health.json",
            log_dir=AWKWARD,
        )
    )
    arguments = parsed["ProgramArguments"]
    assert str(AWKWARD / "ghost-deck") == arguments[0]
    assert str(AWKWARD / "token") in arguments
    assert str(AWKWARD / "health.json") in arguments
    assert parsed["StandardOutPath"] == str(AWKWARD / "mac.out.log")


def test_menubar_awkward_paths_round_trip() -> None:
    parsed = parse(render_menubar(health_file=AWKWARD / "health.json", log_dir=AWKWARD))
    assert str(AWKWARD / "health.json") in parsed["ProgramArguments"]


@pytest.mark.parametrize("bad", ["/tmp/evil\npath", "/tmp/evil\rpath", "/tmp/evil\tpath"])
def test_control_characters_in_paths_are_rejected(bad: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        render_client(token_file=Path(bad))
    with pytest.raises(ValueError, match="control characters"):
        render_menubar(health_file=Path(bad))


def test_nul_and_escape_sequences_are_rejected() -> None:
    with pytest.raises(ValueError, match="control characters"):
        escape_plist_value("/tmp/evil\x00path")
    with pytest.raises(ValueError, match="control characters"):
        escape_plist_value("/tmp/evil\x1bpath")
    with pytest.raises(ValueError, match="control characters"):
        escape_plist_value("/tmp/evil\x7fpath")


def test_escape_neutralizes_xml_syntax() -> None:
    assert escape_plist_value("</string><key>Injected</key>") == (
        "&lt;/string&gt;&lt;key&gt;Injected&lt;/key&gt;"
    )
    # And the neutralized value survives a real plist round trip.
    parsed = parse(render_client(ssh_destination="ghost@deck-box", token_file=Path("/a&b<c>d")))
    assert "/a&b<c>d" in parsed["ProgramArguments"]


def test_invalid_destination_and_ports_are_rejected_at_render_time() -> None:
    with pytest.raises(ValueError, match="invalid SSH destination"):
        render_client(ssh_destination="-oProxyCommand=evil")
    with pytest.raises(ValueError, match="invalid SSH destination"):
        render_client(ssh_destination="ghost@host\nevil")
    with pytest.raises(ValueError, match="local port"):
        render_client(ssh_local_port=0)
    with pytest.raises(ValueError, match="remote port"):
        render_client(ssh_remote_port=65536)


def test_rendered_plists_lint_with_plutil_when_available(tmp_path: Path) -> None:
    plutil = shutil.which("plutil")
    if plutil is None:
        pytest.skip("plutil not available")
    for name, plist in (
        ("client.plist", render_client(token_file=AWKWARD / "token")),
        ("menubar.plist", render_menubar(health_file=AWKWARD / "health.json")),
    ):
        path = tmp_path / name
        path.write_text(plist, "utf-8")
        result = subprocess.run([plutil, "-lint", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


# -- defaults ----------------------------------------------------------------------------


def test_default_paths_are_the_user_launch_agents_and_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_agent_path(CLIENT_LABEL) == (
        tmp_path / "Library" / "LaunchAgents" / "com.ghost-deck.mac.plist"
    )
    assert default_log_dir() == tmp_path / "Library" / "Logs" / "Ghost Deck"


# -- install-mac CLI ---------------------------------------------------------------------


def install_mac_argv(component: str, *extra: str) -> list[str]:
    return [
        "install-mac",
        "--dry-run",
        "--component",
        component,
        "--executable",
        "/opt/deck/bin/ghost-deck",
        *extra,
    ]


def test_install_mac_client_dry_run_renders_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    exit_code = main(install_mac_argv("client", "--ssh-destination", "ghost@deck-box"))

    captured = capsys.readouterr()
    assert exit_code == 0
    parsed = plistlib.loads(captured.out.encode("utf-8"))
    assert parsed["Label"] == CLIENT_LABEL
    arguments = parsed["ProgramArguments"]
    assert arguments[:2] == ["/opt/deck/bin/ghost-deck", "mac"]
    assert "ghost@deck-box" in arguments
    # Defaults land on the production Mac layout under $HOME.
    token_default = str(
        tmp_path / "Library" / "Application Support" / "Ghost Deck" / "server-token"
    )
    assert token_default in arguments
    # stderr explains the dry run, the intended path, and the bootstrap step.
    assert "dry run: nothing was written" in captured.err
    assert str(tmp_path / "Library" / "LaunchAgents" / f"{CLIENT_LABEL}.plist") in captured.err
    assert "launchctl bootstrap gui/$UID" in captured.err
    # And truly nothing was written.
    assert not (tmp_path / "Library").exists()


def test_install_mac_menubar_dry_run_renders_the_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    exit_code = main(install_mac_argv("menubar"))

    captured = capsys.readouterr()
    assert exit_code == 0
    parsed = plistlib.loads(captured.out.encode("utf-8"))
    assert parsed["Label"] == MENUBAR_LABEL
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ProgramArguments"][1] == "mac-menubar"
    assert not (tmp_path / "Library").exists()


def test_install_mac_refuses_to_run_without_dry_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(
        [
            "install-mac",
            "--component",
            "client",
            "--executable",
            "/opt/deck/bin/ghost-deck",
            "--ssh-destination",
            "ghost@deck-box",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "never mutates" in captured.err
    assert captured.out == ""


def test_install_mac_client_requires_an_ssh_destination(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(install_mac_argv("client"))
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "--ssh-destination" in captured.err
    assert captured.out == ""


def test_install_mac_menubar_rejects_ssh_options(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(install_mac_argv("menubar", "--ssh-destination", "ghost@deck-box"))
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "only to --component client" in captured.err


def test_install_mac_rejects_local_port_mismatch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(
        install_mac_argv(
            "client",
            "--ssh-destination",
            "ghost@deck-box",
            "--ssh-local-port",
            "9000",
        )
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "does not match the --server-url port" in captured.err


def test_install_mac_rejects_malformed_destination_at_argparse(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(install_mac_argv("client", "--ssh-destination", "-oProxyCommand=evil"))
    assert excinfo.value.code == 2
