"""Privacy scan over every committed demo file.

The demo ships in the open: nothing in it may look like a real path, session,
credential, prompt, or address. This scan is deliberately blunt — substring
and pattern checks over the exact bytes in the repository — so a regression
is caught even if the generator's own guarantees change.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

DEMO_DIR = Path(__file__).parent.parent / "demo"

DEMO_FILES = sorted(DEMO_DIR.glob("*"))

#: Substrings that must never appear in any committed demo file.
FORBIDDEN_SUBSTRINGS = (
    "/home/",
    "/Users/",
    "session_key",
    "api_key",
    "apikey",
    "authorization",
    "bearer",
    "secret",
    "password",
    "hermes",
    "ghost_cursor",
)

#: Field names that would indicate prompt/task text leaked into the schema.
FORBIDDEN_FIELDS = ('"task"', '"prompt"', '"token"')

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL = re.compile(r"https?://[^\s\"'<>]+")
BCID = re.compile(r"bc-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
RUN_ID = re.compile(r"run-[0-9a-zA-Z-]+")
#: Long unbroken base64/hex-ish blobs that could hide a credential.
SECRET_BLOB = re.compile(r"[A-Za-z0-9+/]{40,}")

#: The only synthetic shapes the demo is allowed to carry.
SYNTHETIC_BCID_PREFIX = "bc-00000000-0000-4000-8000-"
ALLOWED_URL_PREFIX = "https://example.invalid/"
SYNTHETIC_RUN_ID = re.compile(r"run-demo-\d{4}\Z")


def test_the_demo_directory_is_complete() -> None:
    names = {path.name for path in DEMO_FILES}
    assert names == {"index.html", "demo.css", "demo.js", "scenario.json", "scenario.js"}


@pytest.mark.parametrize("path", DEMO_FILES, ids=lambda p: p.name)
def test_no_forbidden_substrings(path: Path) -> None:
    text = path.read_text("utf-8").lower()
    for needle in FORBIDDEN_SUBSTRINGS:
        assert needle.lower() not in text, f"{path.name} contains {needle!r}"
    for field in FORBIDDEN_FIELDS:
        assert field not in text, f"{path.name} carries a {field} field"


@pytest.mark.parametrize("path", DEMO_FILES, ids=lambda p: p.name)
def test_no_email_addresses(path: Path) -> None:
    assert EMAIL.findall(path.read_text("utf-8")) == []


@pytest.mark.parametrize("path", DEMO_FILES, ids=lambda p: p.name)
def test_only_reserved_synthetic_urls(path: Path) -> None:
    for url in URL.findall(path.read_text("utf-8")):
        assert url.startswith(ALLOWED_URL_PREFIX), f"{path.name} carries URL {url}"


@pytest.mark.parametrize("path", DEMO_FILES, ids=lambda p: p.name)
def test_only_synthetic_session_and_run_ids(path: Path) -> None:
    text = path.read_text("utf-8")
    for bcid in BCID.findall(text):
        assert bcid.startswith(SYNTHETIC_BCID_PREFIX), f"{path.name} carries {bcid}"
    for run_id in RUN_ID.findall(text):
        assert SYNTHETIC_RUN_ID.fullmatch(run_id), f"{path.name} carries {run_id}"


@pytest.mark.parametrize("path", DEMO_FILES, ids=lambda p: p.name)
def test_no_secret_looking_blobs(path: Path) -> None:
    assert SECRET_BLOB.findall(path.read_text("utf-8")) == []


def test_demo_code_has_no_navigational_call_sites() -> None:
    """The page code cannot launch anything even in principle.

    Static complement to the browser navigation-sentinel tests: no
    ``window.open``/location mutation/anchor construction exists anywhere in
    the hand-written page code, the only ``location`` touch is the read of
    ``window.location.search``, and ``cursor://`` strings live solely in the
    generated scenario data, where they are rendered as log text.
    """
    js = (DEMO_DIR / "demo.js").read_text("utf-8")
    for needle in (
        "window.open",
        "location.href",
        "location.assign",
        "location.replace",
        "location =",
        "document.location",
        "registerProtocolHandler",
        'createElement("a")',
        "createElement('a')",
        "cursor://",
    ):
        assert needle not in js, f"demo.js contains {needle!r}"
    location_touches = set(re.findall(r"[\w$.]*location[\w$.]*", js))
    assert location_touches == {"window.location.search"}

    html = (DEMO_DIR / "index.html").read_text("utf-8")
    assert "<a " not in html and "<a>" not in html
    assert "cursor://" not in html and "window.open" not in html

    css = (DEMO_DIR / "demo.css").read_text("utf-8")
    assert "url(" not in css and "cursor://" not in css
