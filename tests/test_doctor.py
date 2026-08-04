"""mac doctor: seven read-only checks, honest verdicts, zero mutations."""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest
from test_health import make_health

from ghost_deck.cli import main
from ghost_deck.mac.doctor import DoctorCheck, format_report, run_doctor
from ghost_deck.mac.health import ClientState, HealthWriter, LinkState
from ghost_deck.mac.menubar import STALE_AFTER

NOW = 1_785_000_000.0

CHECK_NAMES = [
    "platform",
    "executable",
    "token file",
    "ssh binary",
    "health file",
    "local port",
    "freemicro",
]


def write_token(path: Path, mode: int = 0o600) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.write(fd, b"a-valid-token\n")
    finally:
        os.close(fd)
    return path


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run(tmp_path: Path, **overrides: object) -> dict[str, DoctorCheck]:
    arguments: dict[str, object] = {
        "token_file": tmp_path / "server-token",
        "health_file": tmp_path / "health.json",
        "local_port": closed_port(),
        "ssh_path": "/usr/bin/ssh",
        "platform": "darwin",
        "clock": lambda: NOW,
    }
    arguments.update(overrides)
    checks = run_doctor(**arguments)  # type: ignore[arg-type]
    assert [check.name for check in checks] == CHECK_NAMES
    return {check.name: check for check in checks}


def test_platform_check_reports_honestly(tmp_path: Path) -> None:
    assert run(tmp_path, platform="darwin")["platform"].ok is True
    linux = run(tmp_path, platform="linux")["platform"]
    assert linux.ok is False
    assert "requires macOS" in linux.detail


def test_token_checks_missing_permissions_and_valid(tmp_path: Path) -> None:
    missing = run(tmp_path)["token file"]
    assert missing.ok is False
    assert "missing" in missing.detail

    loose = tmp_path / "loose-token"
    write_token(loose, 0o644)
    check = run(tmp_path, token_file=loose)["token file"]
    assert check.ok is False
    assert "chmod 600" in check.detail

    good = tmp_path / "good-token"
    write_token(good)
    check = run(tmp_path, token_file=good)["token file"]
    assert check.ok is True
    assert "0600" in check.detail


def test_token_with_invalid_shape_fails(tmp_path: Path) -> None:
    bad = tmp_path / "bad-token"
    fd = os.open(bad, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.write(fd, b"two words\n")
    finally:
        os.close(fd)
    assert run(tmp_path, token_file=bad)["token file"].ok is False


def test_ssh_binary_check(tmp_path: Path) -> None:
    assert run(tmp_path, ssh_path=str(tmp_path / "no-ssh"))["ssh binary"].ok is False
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 0\n", "utf-8")
    fake_ssh.chmod(0o755)
    assert run(tmp_path, ssh_path=str(fake_ssh))["ssh binary"].ok is True


def test_missing_health_file_fails(tmp_path: Path) -> None:
    # The review-reproduced bug: a missing document read as OK. The health
    # check certifies a live controller, so absence must fail.
    absent = run(tmp_path)["health file"]
    assert absent.ok is False
    assert "missing or unreadable" in absent.detail
    assert "is ghost-deck mac running?" in absent.detail


def test_malformed_health_file_fails(tmp_path: Path) -> None:
    malformed = tmp_path / "broken.json"
    malformed.write_text("{broken", "utf-8")
    assert run(tmp_path, health_file=malformed)["health file"].ok is False


@pytest.mark.parametrize("state", [ClientState.STOPPED, ClientState.FAILED])
def test_stopped_or_failed_controller_fails(tmp_path: Path, state: ClientState) -> None:
    live = tmp_path / "health.json"
    HealthWriter(live).write(make_health(updated_at=NOW - 1.0, client=state))
    check = run(tmp_path, health_file=live)["health file"]
    assert check.ok is False
    assert state.value in check.detail


def test_stale_heartbeat_fails(tmp_path: Path) -> None:
    live = tmp_path / "health.json"
    HealthWriter(live).write(make_health(updated_at=NOW - STALE_AFTER - 1.0))
    check = run(tmp_path, health_file=live)["health file"]
    assert check.ok is False
    assert "stale" in check.detail


def test_materially_future_heartbeat_fails(tmp_path: Path) -> None:
    live = tmp_path / "health.json"
    HealthWriter(live).write(make_health(updated_at=NOW + STALE_AFTER + 60.0))
    check = run(tmp_path, health_file=live)["health file"]
    assert check.ok is False
    assert "future" in check.detail


def test_degraded_controller_is_ok_but_reported_accurately(tmp_path: Path) -> None:
    live = tmp_path / "health.json"
    HealthWriter(live).write(
        make_health(updated_at=NOW - 1.0, feed=LinkState.DOWN, feed_reason="stale")
    )
    check = run(tmp_path, health_file=live)["health file"]
    assert check.ok is True  # the controller itself is alive
    assert "feed: down (stale)" in check.detail


def test_healthy_controller_is_ok_with_detail(tmp_path: Path) -> None:
    live = tmp_path / "health.json"
    HealthWriter(live).write(make_health(updated_at=NOW - 3.0))
    check = run(tmp_path, health_file=live)["health file"]
    assert check.ok is True
    assert "controller: running" in check.detail
    assert "updated: 3s ago" in check.detail


def test_dead_controller_makes_doctor_exit_nonzero(tmp_path: Path) -> None:
    # Everything else can pass; a dead controller alone must fail the run.
    good_token = write_token(tmp_path / "good-token")
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 0\n", "utf-8")
    fake_ssh.chmod(0o755)
    stopped = tmp_path / "health.json"
    HealthWriter(stopped).write(make_health(updated_at=NOW, client=ClientState.STOPPED))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        checks = run(
            tmp_path,
            token_file=good_token,
            ssh_path=str(fake_ssh),
            health_file=stopped,
            local_port=int(listener.getsockname()[1]),
        )
    assert checks["health file"].ok is False
    assert not all(check.ok for check in checks.values())  # doctor exits nonzero


def test_local_port_check_proves_a_tcp_connect(tmp_path: Path) -> None:
    refused = run(tmp_path)["local port"]
    assert refused.ok is False
    assert "refused" in refused.detail

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        check = run(tmp_path, local_port=port)["local port"]
    assert check.ok is True
    assert f"127.0.0.1:{port}" in check.detail


def test_doctor_never_mutates_anything(tmp_path: Path) -> None:
    target = tmp_path / "deck"
    run(target / "token", token_file=target / "token", health_file=target / "health.json")
    assert not target.exists()  # nothing was created, repaired, or written


def test_report_format_is_one_stable_line_per_check(tmp_path: Path) -> None:
    checks = list(run(tmp_path).values())
    report = format_report(checks)
    lines = report.splitlines()
    assert len(lines) == len(CHECK_NAMES)
    for line in lines:
        assert line.startswith(("ok  ", "FAIL"))


def test_cli_doctor_preserves_explicit_flags_given_before_the_subcommand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The review-reproduced bug: values before "doctor" were silently
    # replaced by the subparser's defaults, so the doctor inspected another
    # path and port. Both positions must preserve explicit values.
    token = write_token(tmp_path / "custom-token")
    health = tmp_path / "custom-health.json"
    main(
        [
            "mac",
            "--token-file",
            str(token),
            "--health-file",
            str(health),
            "--server-url",
            "http://127.0.0.1:9999",
            "doctor",
        ]
    )
    out = capsys.readouterr().out
    assert str(token) in out
    assert str(health) in out
    assert "127.0.0.1:9999" in out


def test_cli_doctor_accepts_flags_after_the_subcommand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = write_token(tmp_path / "custom-token")
    main(["mac", "doctor", "--token-file", str(token)])
    assert str(token) in capsys.readouterr().out


def test_cli_doctor_explicit_child_flag_overrides_parent_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = write_token(tmp_path / "before-token")
    after = write_token(tmp_path / "after-token")
    main(["mac", "--token-file", str(before), "doctor", "--token-file", str(after)])
    out = capsys.readouterr().out
    assert str(after) in out
    assert str(before) not in out


@pytest.mark.skipif(sys.platform == "darwin", reason="verdict differs on macOS")
def test_cli_mac_doctor_reports_and_exits_nonzero_off_macos(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "mac",
            "doctor",
            "--token-file",
            str(tmp_path / "server-token"),
            "--health-file",
            str(tmp_path / "health.json"),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "FAIL  platform:" in captured.out
    assert "token file" in captured.out
    assert "freemicro" in captured.out
    # Diagnosis only — nothing was created at either inspected path.
    assert not (tmp_path / "server-token").exists()
    assert not (tmp_path / "health.json").exists()
