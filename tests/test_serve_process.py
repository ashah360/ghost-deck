"""Real-process serve: startup, SIGTERM clean exit, no token in output.

This is the one test that exercises the actual entrypoint, signal handlers,
and logging config end to end, exactly as systemd would run it.
"""

from __future__ import annotations

import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

from conftest import REGISTRY_FIXTURE

_STARTUP_DEADLINE_SECONDS = 30.0


def test_sigterm_exits_cleanly_without_leaking_token(tmp_path: Path) -> None:
    token = "process-test-secret-token-value"
    token_file = tmp_path / "token"
    token_file.write_text(token + "\n", "utf-8")
    token_file.chmod(0o600)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "ghost_deck.cli",
            "serve",
            "--registry",
            str(REGISTRY_FIXTURE),
            "--state",
            str(tmp_path / "state" / "deck.sqlite3"),
            "--token-file",
            str(token_file),
            "--port",
            "0",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    early_stderr = ""
    try:
        assert proc.stderr is not None
        # Bounded wait for the startup log line — no blind sleeps: we read
        # exactly until the server reports it is serving (or the process dies).
        selector = selectors.DefaultSelector()
        selector.register(proc.stderr, selectors.EVENT_READ)
        deadline = time.monotonic() + _STARTUP_DEADLINE_SECONDS
        serving = False
        while time.monotonic() < deadline and not serving:
            if not selector.select(timeout=0.5):
                continue
            line = proc.stderr.readline()
            if line == "":
                break  # process died; the asserts below will report it
            early_stderr += line
            serving = "serving on http://127.0.0.1:" in line
        assert serving, f"server never reported startup:\n{early_stderr}"

        proc.send_signal(signal.SIGTERM)
        stdout, late_stderr = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=15)

    stderr = early_stderr + late_stderr
    assert proc.returncode == 0, stderr
    assert "shutdown signal received" in stderr
    assert "shutdown complete" in stderr
    assert token not in stderr
    assert token not in stdout
