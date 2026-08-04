"""Export verifier: strict GIF checks, negative report shapes, real artifacts.

``verify_gif`` must reject every way the encoded preview could silently
drift from the README's claims — codec, exact dimensions, exact frame rate,
frame count, bounded duration, and the absence of audio. The negative cases
feed synthetic ffprobe reports through a monkeypatched ``probe``; the
positive cases validate the actual local artifacts when they exist
(``artifacts/`` is git-ignored, so those skip on a fresh checkout).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import ghost_deck.demo.export as export
from ghost_deck.demo.export import (
    DURATION_TOLERANCE_S,
    GIF_FPS,
    GIF_HEIGHT,
    GIF_WIDTH,
    ExportError,
    parse_gif_header,
    validate_gif_bytes,
    verify_gif,
)

REPO_ROOT = Path(__file__).parent.parent
GIF_ARTIFACT = REPO_ROOT / "artifacts" / "ghost-deck-demo.gif"
DURATION_MS = 30_000


def gif_report(
    *,
    codec: str = "gif",
    width: int = GIF_WIDTH,
    height: int = GIF_HEIGHT,
    fps: str = f"{GIF_FPS}/1",
    frames: int = 300,
    duration: str = "30.000000",
    extra_streams: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    """An ffprobe-shaped report, conforming unless overridden."""
    stream: dict[str, object] = {
        "codec_type": "video",
        "codec_name": codec,
        "width": width,
        "height": height,
        "avg_frame_rate": fps,
        "nb_read_frames": str(frames),
        "duration": duration,
    }
    return {"streams": [stream, *extra_streams], "format": {"duration": duration}}


def patch_probe(monkeypatch: pytest.MonkeyPatch, report: dict[str, object]) -> None:
    monkeypatch.setattr(export, "probe", lambda path: report)


def test_verify_gif_accepts_a_conforming_report(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_probe(monkeypatch, gif_report())
    summary = verify_gif(Path("preview.gif"), DURATION_MS)
    assert f"{GIF_WIDTH}x{GIF_HEIGHT}" in summary
    assert f"{GIF_FPS}fps" in summary
    assert "no audio" in summary


@pytest.mark.parametrize(
    ("report", "complaint"),
    [
        (gif_report(codec="png"), "codec"),
        (gif_report(width=GIF_WIDTH - 1), "width"),
        (gif_report(height=GIF_HEIGHT - 1), "height"),
        (gif_report(fps="100/6"), "frame rate"),
        (gif_report(frames=290), "frames"),
        (gif_report(duration=f"{30 + 2 * DURATION_TOLERANCE_S:.6f}"), "duration"),
        (
            gif_report(extra_streams=({"codec_type": "audio", "codec_name": "aac"},)),
            "audio",
        ),
    ],
    ids=["codec", "width", "height", "frame-rate", "frame-count", "duration", "audio"],
)
def test_verify_gif_rejects_each_drift(
    monkeypatch: pytest.MonkeyPatch, report: dict[str, object], complaint: str
) -> None:
    patch_probe(monkeypatch, report)
    with pytest.raises(ExportError, match=complaint):
        verify_gif(Path("preview.gif"), DURATION_MS)


def test_verify_gif_uses_container_duration_when_stream_lacks_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = gif_report()
    streams: Any = report["streams"]
    del streams[0]["duration"]
    patch_probe(monkeypatch, report)
    assert "30.00s" in verify_gif(Path("preview.gif"), DURATION_MS)


def test_verify_gif_treats_a_missing_duration_as_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = gif_report()
    streams: Any = report["streams"]
    del streams[0]["duration"]
    report["format"] = {}
    patch_probe(monkeypatch, report)
    with pytest.raises(ExportError, match="duration"):
        verify_gif(Path("preview.gif"), DURATION_MS)


# -- independent byte-level parser -----------------------------------------------


def test_parse_gif_header_rejects_non_gif_bytes(tmp_path: Path) -> None:
    bogus = tmp_path / "bogus.gif"
    bogus.write_bytes(b"NOTAGIF89a" + b"\x00" * 32)
    with pytest.raises(ExportError, match="not a GIF89a"):
        parse_gif_header(bogus)


def test_parse_gif_header_rejects_truncated_data(tmp_path: Path) -> None:
    truncated = tmp_path / "truncated.gif"
    # A valid header claiming a global colour table the data never provides.
    truncated.write_bytes(b"GIF89a" + (800).to_bytes(2, "little") + (450).to_bytes(2, "little"))
    with pytest.raises(ExportError, match="truncated"):
        parse_gif_header(truncated)


# -- the real local artifacts (skipped on a fresh checkout) --------------------------


requires_artifact = pytest.mark.skipif(
    not GIF_ARTIFACT.exists(), reason="run `python -m ghost_deck.demo.export` first"
)


@requires_artifact
def test_real_gif_artifact_passes_strict_verification() -> None:
    summary = verify_gif(GIF_ARTIFACT, DURATION_MS)
    assert f"gif {GIF_WIDTH}x{GIF_HEIGHT} {GIF_FPS}fps 300 frames 30.00s, no audio" in summary


@requires_artifact
def test_real_gif_artifact_passes_independent_byte_parse() -> None:
    assert parse_gif_header(GIF_ARTIFACT) == (GIF_WIDTH, GIF_HEIGHT, 300)
    summary = validate_gif_bytes(GIF_ARTIFACT, DURATION_MS)
    assert "independent byte parse" in summary
