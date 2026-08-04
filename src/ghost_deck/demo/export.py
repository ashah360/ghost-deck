"""Reproducible headless export of the demo page to MP4 + GIF artifacts.

One documented command reproduces everything::

    uv run python -m ghost_deck.demo.export

Pipeline, all local and offline:

1. Regenerate ``demo/scenario.json`` + ``demo/scenario.js`` (deterministic
   bytes; a dirty working tree stays clean if nothing changed).
2. Find a locally installed Chromium/Chrome (``GHOST_DECK_DEMO_BROWSER``
   overrides; otherwise well-known executable names; otherwise Playwright's
   own managed Chromium if one was installed). Never a GUI session.
3. Load ``demo/index.html?export=1`` over ``file://``, await
   ``window.ghostDeckDemo.ready``, then seek fixed 30 fps timestamps and
   capture 1920x1080 PNG frames. Any console error fails the export.
4. Encode ``artifacts/ghost-deck-demo.mp4`` (H.264 yuv420p 1920x1080 30 fps,
   no audio) and an optimized smaller ``artifacts/ghost-deck-demo.gif``.
5. Verify both with ffprobe (codec, dimensions, frame rate, duration, frame
   counts, no audio) and write a 2x2 1920x1080 contact sheet PNG — opening
   factory-white standby, mixed outcomes, Bank 2, final reconnect — for
   visual review.

``artifacts/`` is git-ignored; the videos are local deliverables only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from playwright.sync_api import sync_playwright

from .scenario import (
    BANK_TWO_LANDMARK_MS,
    FPS_HINT,
    OUTCOMES_LANDMARK_MS,
    write_demo_files,
)

WIDTH = 1920
HEIGHT = 1080
GIF_WIDTH = 800
#: The GIF keeps the 16:9 frame, so the height follows from the width.
GIF_HEIGHT = GIF_WIDTH * HEIGHT // WIDTH
GIF_FPS = 10
#: How far the container-reported duration may drift from the frame math.
DURATION_TOLERANCE_S = 0.5

#: Well-known executable names for a locally installed Chromium/Chrome.
BROWSER_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
)

#: Rendering flags that keep screenshots byte-stable across runs.
_DETERMINISM_ARGS = [
    "--force-color-profile=srgb",
    "--force-device-scale-factor=1",
    "--hide-scrollbars",
    "--disable-lcd-text",
]


class ExportError(RuntimeError):
    """A pipeline stage failed in a way the operator must see."""


def find_browser() -> str | None:
    """Path to a local Chromium/Chrome executable, if one exists."""
    override = os.environ.get("GHOST_DECK_DEMO_BROWSER")
    if override:
        return override
    for name in BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found is not None:
            return found
    return None


def frame_timestamps_ms(duration_ms: int, fps: int = FPS_HINT) -> tuple[float, ...]:
    """The exact fixed timestamps the exporter seeks, one per output frame."""
    count = round(duration_ms / 1000 * fps)
    return tuple(index * 1000.0 / fps for index in range(count))


def render_frames(
    demo_dir: Path,
    frames_dir: Path,
    *,
    browser_path: str | None,
    progress: Callable[[str], None] = print,
) -> int:
    """Capture one PNG per 30 fps timestamp; returns the frame count."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    for stale in frames_dir.glob("frame_*.png"):
        stale.unlink()
    url = (demo_dir / "index.html").resolve().as_uri() + "?export=1"
    console_errors: list[str] = []
    with sync_playwright() as playwright:
        launch = playwright.chromium
        if browser_path is not None:
            browser = launch.launch(
                executable_path=browser_path, headless=True, args=_DETERMINISM_ARGS
            )
        else:
            browser = launch.launch(headless=True, args=_DETERMINISM_ARGS)
        try:
            context = browser.new_context(
                viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1
            )
            page = context.new_page()
            page.on(
                "console",
                lambda message: (
                    console_errors.append(message.text) if message.type == "error" else None
                ),
            )
            page.on("pageerror", lambda error: console_errors.append(str(error)))
            page.goto(url)
            page.wait_for_function("() => window.ghostDeckDemo !== undefined")
            page.evaluate("() => window.ghostDeckDemo.ready")
            duration_ms = page.evaluate("() => window.ghostDeckDemo.durationMs")
            timestamps = frame_timestamps_ms(int(duration_ms))
            progress(f"rendering {len(timestamps)} frames at {FPS_HINT} fps ({WIDTH}x{HEIGHT})")
            for index, timestamp in enumerate(timestamps):
                page.evaluate("t => window.ghostDeckDemo.seek(t)", timestamp)
                page.screenshot(path=str(frames_dir / f"frame_{index:05d}.png"))
                if index % 150 == 0:
                    progress(f"  frame {index}/{len(timestamps)}")
        finally:
            browser.close()
    if console_errors:
        raise ExportError("console errors during export: " + "; ".join(console_errors[:5]))
    return len(timestamps)


def _run(argv: Sequence[str]) -> None:
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        raise ExportError(f"{argv[0]} failed ({result.returncode}): {result.stderr[-2000:]}")


def encode_mp4(frames_dir: Path, out: Path) -> None:
    _run(
        [
            "ffmpeg",
            "-y",
            "-framerate",
            str(FPS_HINT),
            "-i",
            str(frames_dir / "frame_%05d.png"),
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "18",
            "-preset",
            "medium",
            "-movflags",
            "+faststart",
            str(out),
        ]
    )


def encode_gif(frames_dir: Path, out: Path) -> None:
    filters = (
        f"fps={GIF_FPS},scale={GIF_WIDTH}:-1:flags=lanczos,"
        "split[a][b];[a]palettegen=stats_mode=diff[p];"
        "[b][p]paletteuse=dither=bayer:bayer_scale=4"
    )
    _run(
        [
            "ffmpeg",
            "-y",
            "-framerate",
            str(FPS_HINT),
            "-i",
            str(frames_dir / "frame_%05d.png"),
            "-filter_complex",
            filters,
            "-loop",
            "0",
            str(out),
        ]
    )


def contact_sheet_picks(frame_count: int) -> tuple[int, int, int, int]:
    """The four review beats: first, mixed outcomes, Bank 2, final reconnect."""

    def at(landmark_ms: int) -> int:
        return min(round(landmark_ms / 1000 * FPS_HINT), frame_count - 1)

    return (0, at(OUTCOMES_LANDMARK_MS), at(BANK_TWO_LANDMARK_MS), frame_count - 1)


def write_contact_sheet(frames_dir: Path, frame_count: int, out: Path) -> tuple[int, ...]:
    """A 2x2 1920x1080 grid of the four review beats; returns their indices."""
    picks = contact_sheet_picks(frame_count)
    argv = ["ffmpeg", "-y"]
    for pick in picks:
        argv += ["-i", str(frames_dir / f"frame_{pick:05d}.png")]
    argv += [
        "-filter_complex",
        "[0:v][1:v]hstack=inputs=2[top];[2:v][3:v]hstack=inputs=2[bottom];"
        "[top][bottom]vstack=inputs=2,scale=1920:1080",
        str(out),
    ]
    _run(argv)
    return picks


def probe(path: Path) -> dict[str, object]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ExportError(f"ffprobe failed for {path}: {result.stderr[-500:]}")
    parsed: dict[str, object] = json.loads(result.stdout)
    return parsed


def _video_stream(report: dict[str, object]) -> dict[str, object]:
    streams = report.get("streams")
    assert isinstance(streams, list)
    for stream in streams:
        assert isinstance(stream, dict)
        if stream.get("codec_type") == "video":
            typed: dict[str, object] = stream
            return typed
    raise ExportError("no video stream found")


def verify_mp4(path: Path, expected_frames: int) -> str:
    report = probe(path)
    stream = _video_stream(report)
    problems: list[str] = []
    if stream.get("codec_name") != "h264":
        problems.append(f"codec {stream.get('codec_name')!r} != h264")
    if (stream.get("width"), stream.get("height")) != (WIDTH, HEIGHT):
        problems.append(f"dimensions {stream.get('width')}x{stream.get('height')}")
    if stream.get("pix_fmt") != "yuv420p":
        problems.append(f"pix_fmt {stream.get('pix_fmt')!r}")
    if stream.get("avg_frame_rate") != f"{FPS_HINT}/1":
        problems.append(f"frame rate {stream.get('avg_frame_rate')!r}")
    if int(str(stream.get("nb_read_frames", 0))) != expected_frames:
        problems.append(f"frames {stream.get('nb_read_frames')!r} != {expected_frames}")
    duration = float(str(stream.get("duration", 0.0)))
    expected_duration = expected_frames / FPS_HINT
    if abs(duration - expected_duration) > 0.2:
        problems.append(f"duration {duration:.2f}s != ~{expected_duration:.2f}s")
    streams = report.get("streams")
    assert isinstance(streams, list)
    if any(isinstance(s, dict) and s.get("codec_type") == "audio" for s in streams):
        problems.append("unexpected audio stream")
    if problems:
        raise ExportError(f"{path.name}: " + "; ".join(problems))
    return (
        f"{path.name}: h264 yuv420p {WIDTH}x{HEIGHT} {FPS_HINT}fps "
        f"{duration:.2f}s {expected_frames} frames, no audio"
    )


def _reported_duration(report: dict[str, object], stream: dict[str, object]) -> float:
    """The stream's duration, falling back to the container's."""
    value = stream.get("duration")
    if value is None:
        container = report.get("format")
        if isinstance(container, dict):
            value = container.get("duration")
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


def verify_gif(path: Path, duration_ms: int) -> str:
    """ffprobe-verify the GIF: codec, exact dimensions, exact frame rate,
    frame count, bounded duration, and the absence of any audio stream."""
    report = probe(path)
    stream = _video_stream(report)
    problems: list[str] = []
    if stream.get("codec_name") != "gif":
        problems.append(f"codec {stream.get('codec_name')!r} != gif")
    if stream.get("width") != GIF_WIDTH:
        problems.append(f"width {stream.get('width')!r} != {GIF_WIDTH}")
    if stream.get("height") != GIF_HEIGHT:
        problems.append(f"height {stream.get('height')!r} != {GIF_HEIGHT}")
    if stream.get("avg_frame_rate") != f"{GIF_FPS}/1":
        problems.append(f"frame rate {stream.get('avg_frame_rate')!r} != {GIF_FPS}/1")
    frames = int(str(stream.get("nb_read_frames", 0)))
    expected_frames = round(duration_ms / 1000 * GIF_FPS)
    if abs(frames - expected_frames) > 2:
        problems.append(f"frames {frames} != ~{expected_frames}")
    duration = _reported_duration(report, stream)
    expected_duration = duration_ms / 1000
    if abs(duration - expected_duration) > DURATION_TOLERANCE_S:
        problems.append(f"duration {duration:.2f}s != ~{expected_duration:.2f}s")
    streams = report.get("streams")
    assert isinstance(streams, list)
    if any(isinstance(s, dict) and s.get("codec_type") == "audio" for s in streams):
        problems.append("unexpected audio stream")
    if problems:
        raise ExportError(f"{path.name}: " + "; ".join(problems))
    return (
        f"{path.name}: gif {GIF_WIDTH}x{GIF_HEIGHT} {GIF_FPS}fps "
        f"{frames} frames {duration:.2f}s, no audio"
    )


def parse_gif_header(path: Path) -> tuple[int, int, int]:
    """Width, height, and frame count parsed straight from the GIF bytes.

    An ffmpeg-independent cross-check: the header magic, the logical screen
    descriptor, and a walk of every image-descriptor block.
    """
    data = path.read_bytes()
    if data[:6] != b"GIF89a":
        raise ExportError(f"{path.name}: not a GIF89a file")
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    frames = 0
    try:
        index = 13
        if data[10] & 0x80:  # global colour table
            index += 3 * (2 ** ((data[10] & 0b111) + 1))
        while index < len(data):
            block = data[index]
            if block == 0x2C:  # image descriptor
                frames += 1
                index += 9
                if data[index] & 0x80:  # local colour table
                    index += 3 * (2 ** ((data[index] & 0b111) + 1))
                index += 2  # descriptor flag byte + LZW minimum code size
                while data[index] != 0:
                    index += 1 + data[index]
                index += 1
            elif block == 0x21:  # extension
                index += 2
                while data[index] != 0:
                    index += 1 + data[index]
                index += 1
            elif block == 0x3B:  # trailer
                break
            else:
                raise ExportError(f"{path.name}: unexpected GIF block 0x{block:02x}")
    except IndexError:
        raise ExportError(f"{path.name}: truncated GIF data") from None
    return width, height, frames


def validate_gif_bytes(path: Path, duration_ms: int) -> str:
    """Independently confirm the encoded GIF's dimensions and frame count."""
    width, height, frames = parse_gif_header(path)
    problems: list[str] = []
    if (width, height) != (GIF_WIDTH, GIF_HEIGHT):
        problems.append(f"dimensions {width}x{height} != {GIF_WIDTH}x{GIF_HEIGHT}")
    expected_frames = round(duration_ms / 1000 * GIF_FPS)
    if abs(frames - expected_frames) > 2:
        problems.append(f"frames {frames} != ~{expected_frames}")
    if problems:
        raise ExportError(f"{path.name}: " + "; ".join(problems))
    return f"{path.name}: GIF89a {width}x{height}, {frames} frames (independent byte parse)"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_export(
    demo_dir: Path,
    artifacts_dir: Path,
    *,
    browser_path: str | None = None,
    progress: Callable[[str], None] = print,
) -> int:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise ExportError("ffmpeg/ffprobe not found on PATH; install ffmpeg first")
    browser = browser_path if browser_path is not None else find_browser()
    progress(f"browser: {browser or 'playwright-managed chromium'}")

    json_path, js_path = write_demo_files(demo_dir)
    progress(f"scenario: {json_path} ({json_path.stat().st_size} bytes), {js_path}")

    frames_dir = artifacts_dir / "frames"
    frame_count = render_frames(demo_dir, frames_dir, browser_path=browser, progress=progress)
    duration_ms = round(frame_count * 1000 / FPS_HINT)

    mp4_path = artifacts_dir / "ghost-deck-demo.mp4"
    gif_path = artifacts_dir / "ghost-deck-demo.gif"
    sheet_path = artifacts_dir / "contact-sheet.png"
    encode_mp4(frames_dir, mp4_path)
    encode_gif(frames_dir, gif_path)
    picks = write_contact_sheet(frames_dir, frame_count, sheet_path)

    progress(verify_mp4(mp4_path, frame_count))
    progress(verify_gif(gif_path, duration_ms))
    progress(validate_gif_bytes(gif_path, duration_ms))
    progress(f"{sheet_path.name}: 2x2 grid of frames {picks}")
    for pick in picks:
        frame = frames_dir / f"frame_{pick:05d}.png"
        progress(f"  frame_{pick:05d}.png sha256={_sha256(frame)[:16]}...")
    mp4_mb = mp4_path.stat().st_size / 1e6
    gif_mb = gif_path.stat().st_size / 1e6
    progress(f"mp4 {mp4_mb:.1f} MB, gif {gif_mb:.1f} MB")
    return frame_count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the Ghost Deck demo to MP4/GIF artifacts, then verify them."
    )
    parser.add_argument("--demo-dir", type=Path, default=Path("demo"))
    parser.add_argument("--artifacts-dir", type=Path, default=Path("artifacts"))
    parser.add_argument(
        "--browser",
        default=None,
        help="explicit Chromium/Chrome executable (default: auto-discover)",
    )
    args = parser.parse_args(argv)
    try:
        run_export(args.demo_dir, args.artifacts_dir, browser_path=args.browser)
    except ExportError as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - thin module entry point
    raise SystemExit(main())
