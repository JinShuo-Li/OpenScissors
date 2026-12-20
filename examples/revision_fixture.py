"""Deterministic synthetic twin of the Waterline revision benchmark.

The fixture generates its own redistributable media outside the project
document, then builds ordinary OpenScissors projects for five named revisions:

- ``original``: the 960-frame synthetic cut with a fading embedded label,
  bilingual captions, three staggered panel entrances, a stereo score and a
  manual gain key.
- ``repair``: an editable feathered patch layer covering frames [768, 840).
- ``brush-title``: swaps the title art source on frames [0, 96) and [864, 960).
- ``audio-only``: changes only the score clip's gain automation.
- ``noop``: an unchanged save of the original document.

No third-party media is downloaded or bundled. The real Waterline film is
recorded only as an external reference and fingerprint.

    python examples/revision_fixture.py demo/revision
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.captions import Cue, Style
from openscissors.edit import Mixdown, Place, Register, Replace, Visual, apply
from openscissors.effects import Card, CardText, Grade, Key, Mask, Picture
from openscissors.media import probe
from openscissors.model import Marker
from openscissors.sound import GainKey, Mix
from openscissors.store import Store

FIXTURE_ID = "waterline-synthetic-twin/1"
FPS = 30
FRAMES = 960
SECONDS = 32
WIDTH = 640
HEIGHT = 360
PROXY_SIZE = (320, 180)
SAMPLE_RATE = 48000
SAMPLES = 1_536_000
BPM = 75
BEAT_FRAMES = 24
BAR_FRAMES = 96
BARS = 10
FADE_FRAMES = 8

# Timeline boundaries mirror examples/waterline.py: ten four-beat bars.
SHOTS = (
    ("reflection", 0, 96),
    ("island", 96, 192),
    ("clock", 192, 288),
    ("stadium", 288, 384),
    ("roof", 384, 432),
    ("court", 432, 480),
    ("bridge", 480, 576),
    ("pair", 576, 672),
    ("single", 672, 768),
    ("last-light", 768, 864),
    ("dusk", 864, 960),
)
PANEL_ENTRANCES = (
    ("Left", "panel-left", 288, 384, 96, 0.47),
    ("Center", "panel-center", 312, 384, 192, 0.54),
    ("Right", "panel-right", 336, 384, 288, 0.52),
)
REPAIR_WINDOW = (768, 840)
TITLE_WINDOWS = ((0, 96), (864, 960))
# Normalized top-left box of the label baked into the aerial source video.
LABEL_BOX = {"x": 0.56, "y": 0.30, "width": 0.34, "height": 0.16}
LABEL_PIXELS = (358, 108, 218, 58)
# Normalized center box and feather of the editable repair patch.
REPAIR_MASK = {"x": 0.73, "y": 0.38, "width": 0.36, "height": 0.20, "feather": 0.025}

REVISION_NAMES = ("original", "repair", "brush-title", "audio-only", "noop")
DEPENDENCY_WINDOWS: dict[str, dict[str, Any]] = {
    "original": {"video": (), "audio": False},
    "repair": {"video": (REPAIR_WINDOW,), "audio": False},
    "brush-title": {"video": TITLE_WINDOWS, "audio": False},
    "audio-only": {"video": (), "audio": True},
    "noop": {"video": (), "audio": False},
}
REVISION_CHANGED_TRACKS: dict[str, tuple[str, ...]] = {
    "original": (),
    "repair": ("Repair",),
    "brush-title": ("Brush",),
    "audio-only": ("Score",),
    "noop": (),
}
REVISION_ADDED_ASSETS: dict[str, tuple[str, ...]] = {
    "original": (),
    "repair": (),
    "brush-title": ("title-brush",),
    "audio-only": (),
    "noop": (),
}

MEDIA_FILES = (
    "media/aerial.mp4",
    "media/aerial-proxy.mp4",
    "media/score.wav",
    "media/title-original.png",
    "media/title-brush.png",
)

# The real Waterline film remains external; only its identity is recorded.
REAL_FILM = {
    "title": "Aerial Footage of SJTU",
    "source": (
        "https://global.sjtu.edu.cn/storage/file/2023/06/"
        "3eabce8b81fea17698e5991660bfe229.mp4"
    ),
    "sha256": "567289c21c471b88668d1d6430f15df0a2e188b70ac0b4c725138287dcd6ec5d",
    "included": False,
    "reference": "examples/waterline.py",
    "note": "External real-media benchmark; never downloaded or bundled by this fixture.",
}

_GRADE = Grade(contrast=1.05, saturation=0.9, temperature=0.03)
_SCORE_KEYS = (
    GainKey(at=0, gain_db=-1.5),
    GainKey(at=Fraction(768, FPS), gain_db=-6.0),
    GainKey(at=Fraction(840, FPS), gain_db=-6.0),
    GainKey(at=Fraction(864, FPS), gain_db=-1.5),
)
_AUDIO_REVISION_KEYS = (
    GainKey(at=0, gain_db=-3.0),
    GainKey(at=Fraction(768, FPS), gain_db=-4.5),
    GainKey(at=Fraction(840, FPS), gain_db=-4.5),
    GainKey(at=Fraction(864, FPS), gain_db=-3.0),
)


def _keys(channel: str, points: tuple[tuple[int, float], ...]) -> tuple[Key, ...]:
    return tuple(
        Key(channel=channel, frame=frame, value=value, ease="smooth")
        for frame, value in points
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _run_ffmpeg(*args: str) -> None:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("FFmpeg is required to generate the revision fixture media")
    result = subprocess.run(
        [executable, "-nostdin", "-v", "error", "-y", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"FFmpeg failed: {result.stderr.strip()[-2000:]}")


def _ffprobe_video(path: Path) -> dict[str, Any]:
    executable = shutil.which("ffprobe")
    if not executable:
        raise RuntimeError("ffprobe is required to inspect generated fixture media")
    result = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=codec_name,width,height,avg_frame_rate,nb_read_frames,duration",
            "-of",
            "json",
            str(path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"ffprobe failed: {result.stderr.strip()[-1000:]}")
    streams = json.loads(result.stdout).get("streams") or []
    if not streams:
        raise RuntimeError(f"No video stream in {path}")
    stream = streams[0]
    return {
        "codec": stream.get("codec_name"),
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "fps": stream.get("avg_frame_rate"),
        "frames": int(stream["nb_read_frames"]),
        "duration": float(stream["duration"]),
    }


def _write_label(path: Path) -> None:
    """Draw the abstract label plate baked into the aerial footage."""
    width, height = LABEL_PIXELS[2], LABEL_PIXELS[3]
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1),
        radius=10,
        fill=(12, 24, 34, 220),
        outline=(240, 220, 160, 255),
        width=3,
    )
    for x, w, color in (
        (16, 60, (245, 235, 205, 255)),
        (86, 42, (245, 235, 205, 255)),
        (138, 64, (120, 200, 230, 255)),
    ):
        draw.rectangle((x, 18, x + w, 28), fill=color)
        draw.rectangle((x, 34, x + int(w * 0.7), 40), fill=(200, 205, 210, 230))
    image.save(path)


def _title_polyline(index: int, variant: int, width: int, height: int) -> list[tuple[float, float]]:
    points = []
    for step in range(25):
        x = width * (0.06 + 0.88 * step / 24)
        phase = 0.7 * step / 24 * math.tau + index * 0.55 + variant * 1.3
        y = height * (0.2 + 0.145 * index) + math.sin(phase) * height * 0.075
        points.append((x, y))
    return points


def _write_title_art(path: Path, variant: str) -> None:
    """Draw transparent brush-like title art; two visually distinct variants."""
    scale = 3
    width, height = 320, 96
    image = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    if variant == "original":
        palette = ((245, 237, 208, 255), (214, 196, 150, 240), (240, 205, 120, 235))
        seed, stroke = 0, 16
    else:
        palette = ((255, 142, 102, 255), (250, 196, 110, 245), (250, 235, 200, 240))
        seed, stroke = 1, 20
    for index in range(5):
        points = [
            (x * scale, y * scale)
            for x, y in _title_polyline(index, seed, width, height)
        ]
        thickness = int(stroke * scale * (1.0 - 0.1 * index))
        draw.line(points, fill=palette[index % len(palette)], width=thickness, joint="curve")
        x, y = points[-1]
        radius = thickness / 2
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=palette[index % len(palette)])
    image.resize((width, height), Image.Resampling.LANCZOS).save(path)


def _write_score(path: Path) -> None:
    """Write an exact 1,536,000-sample stereo 48 kHz score."""
    attack = 0.012
    beat = 0.8
    bar = 3.2
    chords = (
        (50, 57, 62),
        (43, 50, 55),
        (47, 54, 59),
        (45, 52, 57),
        (50, 57, 62),
        (43, 50, 55),
        (47, 54, 59),
        (45, 52, 57),
        (50, 57, 62),
        (43, 50, 55),
    )

    def midi_hz(note: int) -> float:
        return 440.0 * 2 ** ((note - 69) / 12)

    left = np.zeros(SAMPLES, dtype=np.float64)
    right = np.zeros(SAMPLES, dtype=np.float64)
    for bar_index, chord in enumerate(chords):
        for beat_index in range(4):
            onset = bar_index * bar + beat_index * beat
            notes = chord if beat_index % 2 == 0 else chord[:2]
            for note_index, note in enumerate(notes):
                start = int(onset * SAMPLE_RATE)
                if start >= SAMPLES:
                    continue
                velocity = 0.16 if beat_index % 2 == 0 else 0.10
                duration = 1.5
                length = min(int(duration * SAMPLE_RATE), SAMPLES - start)
                tt = np.arange(length, dtype=np.float64) / SAMPLE_RATE
                envelope = (1 - np.exp(-tt / attack)) * np.exp(
                    -tt / (0.55 if beat_index % 2 == 0 else 0.35)
                )
                pitch = midi_hz(note + (12 if note_index else 0))
                signal = np.zeros(length, dtype=np.float64)
                for harmonic, amplitude in ((1, 1.0), (2, 0.4), (3, 0.18), (4, 0.08)):
                    signal += amplitude * np.sin(
                        2 * np.pi * pitch * harmonic * tt + harmonic * 0.3
                    )
                signal *= envelope * velocity
                left[start : start + length] += signal * 0.85
                right[start : start + length] += signal * 0.55
                harp_start = start
                if harp_start < SAMPLES:
                    harp_length = min(int(0.9 * SAMPLE_RATE), SAMPLES - harp_start)
                    ht = np.arange(harp_length, dtype=np.float64) / SAMPLE_RATE
                    harp_pitch = midi_hz(chord[-1] + 24)
                    harp = (
                        np.sin(2 * np.pi * harp_pitch * ht)
                        + 0.35
                        * np.sin(2 * np.pi * harp_pitch * 2 * ht)
                        * np.exp(-ht / 0.08)
                    )
                    harp *= (1 - np.exp(-ht / 0.004)) * np.exp(-ht / 0.22) * 0.12
                    left[harp_start : harp_start + harp_length] += harp * 0.45
                    right[harp_start : harp_start + harp_length] += harp * 0.85
    mix = np.tanh(np.stack([left, right], axis=1) * 0.9) * 0.8
    pcm = (mix * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm.tobytes())


def media_paths(directory: Path | str) -> dict[str, Path]:
    root = Path(directory).resolve()
    return {name.removeprefix("media/"): root / name for name in MEDIA_FILES}


def generate_media(directory: Path | str, *, force: bool = False) -> dict[str, Any]:
    """Generate deterministic external media for the synthetic Waterline twin."""
    root = Path(directory).resolve()
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    paths = media_paths(root)
    if not force and all(path.is_file() for path in paths.values()):
        return media_manifest(root)
    label = media / "label.png"
    _write_label(label)
    fade_time = FADE_FRAMES / FPS
    label_start = REPAIR_WINDOW[0] / FPS
    label_out = (REPAIR_WINDOW[1] - FADE_FRAMES) / FPS
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={WIDTH}x{HEIGHT}:rate={FPS}:duration={SECONDS}",
        "-loop",
        "1",
        "-framerate",
        str(FPS),
        "-t",
        str(SECONDS),
        "-i",
        str(label),
        "-filter_complex",
        (
            "[1:v]format=rgba,"
            f"fade=t=in:st={label_start:.9f}:d={fade_time:.9f}:alpha=1,"
            f"fade=t=out:st={label_out:.9f}:d={fade_time:.9f}:alpha=1,"
            "setpts=PTS-STARTPTS[lbl];"
            f"[0:v][lbl]overlay=x={LABEL_PIXELS[0]}:y={LABEL_PIXELS[1]}:"
            f"enable='between(n,{REPAIR_WINDOW[0]},{REPAIR_WINDOW[1] - 1})',"
            "format=yuv420p[v]"
        ),
        "-map",
        "[v]",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-frames:v",
        str(FRAMES),
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        str(paths["aerial.mp4"]),
    )
    label.unlink(missing_ok=True)
    _run_ffmpeg(
        "-i",
        str(paths["aerial.mp4"]),
        "-vf",
        f"scale={PROXY_SIZE[0]}:{PROXY_SIZE[1]}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "26",
        "-frames:v",
        str(FRAMES),
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-an",
        str(paths["aerial-proxy.mp4"]),
    )
    _write_title_art(paths["title-original.png"], "original")
    _write_title_art(paths["title-brush.png"], "brush")
    _write_score(paths["score.wav"])
    return media_manifest(root)


def media_manifest(directory: Path | str) -> dict[str, Any]:
    """Return content fingerprints and structural facts for generated media."""
    root = Path(directory).resolve()
    files: dict[str, dict[str, Any]] = {}
    for name in MEDIA_FILES:
        path = root / name
        if not path.is_file():
            raise FileNotFoundError(f"Missing fixture media: {path}")
        entry: dict[str, Any] = {
            "path": name,
            "sha256": _sha256(path),
            "bytes": path.stat().st_size,
        }
        if name.endswith((".mp4",)):
            entry["video"] = _ffprobe_video(path)
        files[name.removeprefix("media/")] = entry
    score_path = root / "media/score.wav"
    with wave.open(str(score_path), "rb") as handle:
        score = {
            "channels": handle.getnchannels(),
            "sample_rate": handle.getframerate(),
            "frames": handle.getnframes(),
            "duration": handle.getnframes() / handle.getframerate(),
        }
    return {
        "fixture": FIXTURE_ID,
        "label": "synthetic",
        "resolution": [WIDTH, HEIGHT],
        "proxy_resolution": list(PROXY_SIZE),
        "fps": FPS,
        "frames": FRAMES,
        "seconds": SECONDS,
        "sample_rate": SAMPLE_RATE,
        "samples": SAMPLES,
        "score": score,
        "files": files,
    }


def _card_assets() -> tuple[Asset, Asset, Asset]:
    shade = Asset(
        id="ink-shade",
        kind="card",
        card=Card(
            box=(0, 0, 1, 1),
            radius=0,
            gradient=("#081C2B00", "#081C2BB5"),
            padding=0,
        ),
    )
    opening = Asset(
        id="title-card-opening",
        kind="card",
        card=Card(
            box=(0.05, 0.56, 0.6, 0.34),
            radius=0,
            padding=0,
            fill="#00000000",
            lines=(
                CardText(
                    text="水 线 · 合 成 副 本",
                    size=0.07,
                    align="center",
                    color="#FFFDF1",
                ),
                CardText(
                    text="Waterline · Synthetic Twin",
                    size=0.03,
                    align="center",
                    color="#D7E3E8",
                ),
            ),
        ),
    )
    closing = Asset(
        id="title-card-closing",
        kind="card",
        card=Card(
            box=(0.14, 0.6, 0.72, 0.3),
            radius=0,
            padding=0,
            fill="#00000000",
            lines=(
                CardText(
                    text="OpenScissors",
                    size=0.064,
                    align="center",
                    color="#FFFDF1",
                ),
                CardText(
                    text="剪辑与配乐 · 合成修订基准",
                    size=0.028,
                    align="center",
                    color="#D7E3E8",
                ),
            ),
        ),
    )
    return shade, opening, closing


def _caption_styles() -> tuple[Style, ...]:
    return (
        Style(
            name="English",
            font="DejaVu Sans",
            size=20,
            color="#FFFDF1",
            outline=1,
            outline_color="#081C2B",
            alignment=2,
            margin=16,
        ),
        Style(
            name="Chinese",
            font="Noto Sans CJK SC",
            size=18,
            color="#FFFDF1",
            outline=1,
            outline_color="#081C2B",
            alignment=2,
            margin=40,
        ),
    )


def _caption_cues() -> tuple[Cue, ...]:
    pairs = (
        ("open", 12, 84, "Waterline · synthetic twin", "水线 · 合成修订基准"),
        ("middle", 420, 492, "A measured repair and title revision", "可编辑的修复与字幕修订"),
        ("close", 876, 948, "OpenScissors · synthetic revision", "剪辑与配乐 · 合成修订"),
    )
    cues = []
    for name, start, end, english, chinese in pairs:
        cues.append(
            Cue(id=f"en-{name}", span=dict(start=start, end=end), text=english, style="English")
        )
        cues.append(
            Cue(id=f"zh-{name}", span=dict(start=start, end=end), text=chinese, style="Chinese")
        )
    return tuple(cues)


def _title_picture(kind: str) -> Picture:
    keys = _keys("opacity", ((0, 0.0), (14, 0.96), (74, 0.96), (95, 0.0)))
    if kind == "opening":
        return Picture(x=0.32, y=0.44, scale=0.5, keys=keys)
    return Picture(x=0.68, y=0.54, scale=0.46, keys=keys)


def manual_override_pictures() -> dict[str, Picture]:
    """Manual picture overrides used to verify revision preservation."""
    return {
        "brush-opening": Picture(
            x=0.32,
            y=0.44,
            scale=0.5,
            keys=_keys("opacity", ((0, 0.0), (14, 0.82), (74, 0.82), (95, 0.0))),
        ),
        "last-light": Picture(
            grade=Grade(contrast=1.05, saturation=0.9, temperature=0.03, exposure=0.25)
        ),
    }


def manual_override_operations() -> tuple[Visual, ...]:
    """Return ordinary operations that manually override two picture layers."""
    pictures = manual_override_pictures()
    return (
        Visual(track="Brush", clip_id="brush-opening", settings=pictures["brush-opening"]),
        Visual(track="Picture", clip_id="last-light", settings=pictures["last-light"]),
    )


def repair_clip() -> Clip:
    """The editable feathered repair layer covering the fading label."""
    return Clip(
        id="repair-patch",
        asset="aerial",
        span=FrameRange(start=REPAIR_WINDOW[0], end=REPAIR_WINDOW[1]),
        # Sample the nearby clean source window rather than the labelled frames.
        source_in=Fraction(REPAIR_WINDOW[1], FPS),
        picture=Picture(
            mask=Mask(
                shape="rectangle",
                x=REPAIR_MASK["x"],
                y=REPAIR_MASK["y"],
                width=REPAIR_MASK["width"],
                height=REPAIR_MASK["height"],
                feather=REPAIR_MASK["feather"],
                action="clip",
            ),
            keys=(
                Key(channel="opacity", frame=0, value=1.0, ease="linear"),
                Key(channel="opacity", frame=REPAIR_WINDOW[1] - REPAIR_WINDOW[0] - 1, value=1.0, ease="linear"),
            ),
        ),
    )


def audio_revision_mix() -> Mix:
    return Mix(gain_keys=_AUDIO_REVISION_KEYS, fade_out=24)


def build_project(directory: Path | str) -> Project:
    """Build the original revision project referencing generated external media."""
    root = Path(directory).resolve()
    if not all(path.is_file() for path in media_paths(root).values()):
        generate_media(root)
    aerial = probe("aerial", root / "media/aerial.mp4").model_copy(
        update={"path": "media/aerial.mp4", "proxy": "media/aerial-proxy.mp4"}
    )
    score = probe("score", root / "media/score.wav").model_copy(
        update={"path": "media/score.wav"}
    )
    title_art = probe("title-art", root / "media/title-original.png").model_copy(
        update={"path": "media/title-original.png"}
    )
    shade, opening_card, closing_card = _card_assets()
    picture_clips = []
    for name, start, end in SHOTS:
        picture: dict[str, Any] = {"grade": _GRADE}
        if name == "reflection":
            picture["keys"] = _keys("opacity", ((0, 0.55), (18, 1.0)))
        elif name == "dusk":
            picture["keys"] = _keys("opacity", ((0, 1.0), (20, 0.65), (74, 0.45), (95, 0.0)))
        picture_clips.append(
            Clip(
                id=name,
                asset="aerial",
                span=dict(start=start, end=end),
                source_in=Fraction(start, FPS),
                picture=Picture(**picture),
            )
        )
    panel_tracks = []
    for index, (track_id, clip_id, start, end, frame, center) in enumerate(PANEL_ENTRANCES):
        panel_tracks.append(
            Track(
                id=track_id,
                kind="video",
                clips=(
                    Clip(
                        id=clip_id,
                        asset="aerial",
                        span=dict(start=start, end=end),
                        source_in=Fraction(frame, FPS),
                        picture=Picture(
                            grade=_GRADE,
                            x=(index + 0.5) / 3,
                            crop=(center - 0.167, 0, center + 0.167, 1),
                        ),
                    ),
                ),
            )
        )
    tracks = (
        Track(id="Picture", kind="video", clips=tuple(picture_clips)),
        Track(id="Repair", kind="video"),
        *panel_tracks,
        Track(
            id="Shade",
            kind="video",
            clips=(
                Clip(
                    id="shade",
                    asset="ink-shade",
                    span=dict(start=0, end=96),
                    picture=Picture(
                        keys=_keys("opacity", ((0, 0.75), (18, 1.0), (76, 1.0), (95, 0.0)))
                    ),
                ),
            ),
        ),
        Track(
            id="Brush",
            kind="video",
            clips=(
                Clip(
                    id="brush-opening",
                    asset="title-art",
                    span=dict(start=TITLE_WINDOWS[0][0], end=TITLE_WINDOWS[0][1]),
                    picture=_title_picture("opening"),
                ),
                Clip(
                    id="brush-closing",
                    asset="title-art",
                    span=dict(start=TITLE_WINDOWS[1][0], end=TITLE_WINDOWS[1][1]),
                    picture=_title_picture("closing"),
                ),
            ),
        ),
        Track(
            id="Titles",
            kind="video",
            clips=(
                Clip(
                    id="title-opening",
                    asset="title-card-opening",
                    span=dict(start=TITLE_WINDOWS[0][0], end=TITLE_WINDOWS[0][1]),
                    picture=Picture(
                        keys=_keys(
                            "opacity", ((0, 0.0), (15, 1.0), (75, 1.0), (95, 0.0))
                        )
                    ),
                ),
                Clip(
                    id="title-closing",
                    asset="title-card-closing",
                    span=dict(start=TITLE_WINDOWS[1][0], end=TITLE_WINDOWS[1][1]),
                    picture=Picture(
                        keys=_keys(
                            "opacity", ((0, 0.0), (15, 1.0), (75, 1.0), (95, 0.0))
                        )
                    ),
                ),
            ),
        ),
        Track(
            id="Score",
            kind="audio",
            clips=(
                Clip(
                    id="score",
                    asset="score",
                    span=dict(start=0, end=FRAMES),
                    mix=Mix(gain_keys=_SCORE_KEYS, fade_out=12),
                ),
            ),
        ),
    )
    sequence = Sequence(
        id="main",
        width=WIDTH,
        height=HEIGHT,
        fps=FPS,
        sample_rate=SAMPLE_RATE,
        background="#10181C",
        tracks=tracks,
        styles=_caption_styles(),
        cues=_caption_cues(),
        markers=tuple(
            Marker(id=f"bar-{index + 1}", at=index * BAR_FRAMES, kind="beat", text=f"Bar {index + 1}")
            for index in range(BARS)
        ),
    )
    return Project(
        assets=(aerial, score, title_art, shade, opening_card, closing_card),
        sequences=(sequence,),
    )


def revision_operations(directory: Path | str, name: str) -> tuple[Any, ...]:
    """Return the ordinary edit operations that produce a named revision."""
    if name not in REVISION_NAMES:
        raise ValueError(f"Unknown revision: {name}")
    root = Path(directory).resolve()
    if name in ("original", "noop"):
        return ()
    if name == "repair":
        return (Place(track="Repair", clip=repair_clip()),)
    if name == "brush-title":
        art = probe("title-brush", root / "media/title-brush.png").model_copy(
            update={"path": "media/title-brush.png"}
        )
        return (
            Register(asset=art),
            Replace(track="Brush", clip_id="brush-opening", asset="title-brush", source_in=0),
            Replace(track="Brush", clip_id="brush-closing", asset="title-brush", source_in=0),
        )
    return (
        Mixdown(
            sequence="main",
            track="Score",
            clip_id="score",
            settings=audio_revision_mix(),
        ),
    )


def apply_revision(
    project: Project, name: str, *, root: Path | str | None = None
) -> Project:
    """Apply a named revision through the ordinary atomic edit engine."""
    if name not in REVISION_NAMES:
        raise ValueError(f"Unknown revision: {name}")
    if name == "brush-title" and root is None:
        raise ValueError("brush-title requires the fixture root directory")
    operations = revision_operations(root if root is not None else ".", name)
    return apply(project, *operations, root=root)


def revision_path(directory: Path | str, name: str) -> Path:
    if name not in REVISION_NAMES:
        raise ValueError(f"Unknown revision: {name}")
    return Path(directory).resolve() / f"{name}.osc.json"


def save_revisions(directory: Path | str, *, force: bool = False) -> dict[str, Any]:
    """Generate media and save every named revision as an independent project."""
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    paths = {name: revision_path(root, name) for name in REVISION_NAMES}
    existing = [path for path in paths.values() if path.exists()]
    if existing and not force:
        raise FileExistsError(f"Revision projects already exist: {existing[0]}")
    if force:
        for path in existing:
            path.unlink()
    media = generate_media(root, force=force)
    original = build_project(root)
    summaries: dict[str, Any] = {}

    def record(name: str, project: Project) -> None:
        path = paths[name]
        summaries[name] = {
            "path": str(path),
            "revision": project.revision,
            "sha256": _sha256(path),
            "timeline": timeline_boundaries(project),
        }

    original_store = Store(paths["original"])
    original_project = original_store.create(original)
    record("original", original_project)
    for name in ("repair", "brush-title", "audio-only"):
        store = Store(paths[name])
        store.create(original)
        project = store.commit(*revision_operations(root, name))
        record(name, project)
    noop_store = Store(paths["noop"])
    noop_project = noop_store.create(original)
    noop_project = noop_store.commit()
    record("noop", noop_project)
    return {
        "fixture": FIXTURE_ID,
        "label": "synthetic",
        "root": str(root),
        "media": media,
        "revisions": summaries,
        "noop_matches_original": paths["original"].read_bytes() == paths["noop"].read_bytes(),
        "external_reference": REAL_FILM,
    }


def load_revision(directory: Path | str, name: str) -> Project:
    path = revision_path(directory, name)
    if not path.is_file():
        raise FileNotFoundError(f"Revision project not found: {path}")
    return Store(path).load()


def timeline_boundaries(project: Project, sequence: str = "main") -> dict[str, Any]:
    """Stable timeline structure used to compare revisions."""
    seq = project.sequence(sequence)
    return {
        "fps": str(seq.fps),
        "sample_rate": seq.sample_rate,
        "width": seq.width,
        "height": seq.height,
        "duration_frames": seq.duration_frames,
        "sample_at_end": seq.sample_at(seq.duration_frames),
        "tracks": {
            track.id: [
                {
                    "id": clip.id,
                    "start": clip.span.start,
                    "end": clip.span.end,
                    "asset": clip.asset,
                }
                for clip in track.clips
            ]
            for track in seq.tracks
        },
        "markers": [
            {"id": marker.id, "at": marker.at, "kind": marker.kind} for marker in seq.markers
        ],
        "cues": [
            {
                "id": cue.id,
                "start": cue.span.start,
                "end": cue.span.end,
                "style": cue.style,
                "text": cue.text,
            }
            for cue in seq.cues
        ],
    }


def asset_identities(project: Project) -> dict[str, dict[str, Any]]:
    """Source identities that unrelated edits must preserve."""
    identities = {}
    for asset in project.assets:
        identities[asset.id] = {
            "kind": asset.kind,
            "path": asset.path,
            "fingerprint": asset.info.fingerprint,
            "proxy": asset.proxy,
            "duration": None if asset.duration is None else str(asset.duration),
            "streams": list(asset.streams),
        }
    return identities


def boundary_mismatches(before: Project, after: Project) -> list[str]:
    """Compare frame/sample invariants and original clip spans between revisions."""
    mismatches: list[str] = []
    seq_before, seq_after = before.sequence("main"), after.sequence("main")
    for field in ("width", "height", "fps", "sample_rate", "background"):
        if getattr(seq_before, field) != getattr(seq_after, field):
            mismatches.append(f"{field} changed")
    if seq_after.duration_frames != seq_before.duration_frames:
        mismatches.append(
            f"duration_frames {seq_before.duration_frames} -> {seq_after.duration_frames}"
        )
    if seq_after.duration_frames != FRAMES:
        mismatches.append(f"duration_frames is {seq_after.duration_frames}, expected {FRAMES}")
    if seq_after.sample_at(seq_after.duration_frames) != SAMPLES:
        mismatches.append("absolute sample clock at sequence end changed")
    if seq_after.markers != seq_before.markers:
        mismatches.append("markers changed")
    if seq_after.cues != seq_before.cues:
        mismatches.append("caption cues changed")
    after_tracks = {track.id: track for track in seq_after.tracks}
    for track in seq_before.tracks:
        updated = after_tracks.get(track.id)
        if updated is None:
            mismatches.append(f"track missing: {track.id}")
            continue
        if updated.kind != track.kind:
            mismatches.append(f"track kind changed: {track.id}")
        updated_clips = {clip.id: clip for clip in updated.clips}
        for clip in track.clips:
            counterpart = updated_clips.get(clip.id)
            if counterpart is None:
                mismatches.append(f"clip missing: {track.id}/{clip.id}")
            elif (counterpart.span.start, counterpart.span.end) != (
                clip.span.start,
                clip.span.end,
            ):
                mismatches.append(
                    f"clip span changed: {track.id}/{clip.id} "
                    f"[{clip.span.start},{clip.span.end}) -> "
                    f"[{counterpart.span.start},{counterpart.span.end})"
                )
        for clip in updated.clips:
            if not 0 <= clip.span.start < clip.span.end <= seq_after.duration_frames:
                mismatches.append(f"clip out of timeline bounds: {track.id}/{clip.id}")
    return mismatches


def source_identity_mismatches(
    before: Project, after: Project, *, allowed_added: tuple[str, ...] = ()
) -> list[str]:
    """Check that existing source identities are untouched by a revision."""
    mismatches: list[str] = []
    before_ids, after_ids = asset_identities(before), asset_identities(after)
    for asset_id, identity in before_ids.items():
        if asset_id not in after_ids:
            mismatches.append(f"asset missing: {asset_id}")
        elif after_ids[asset_id] != identity:
            mismatches.append(f"asset identity changed: {asset_id}")
    for asset_id in after_ids:
        if asset_id not in before_ids and asset_id not in allowed_added:
            mismatches.append(f"unexpected asset added: {asset_id}")
    return mismatches


def unrelated_track_mismatches(
    before: Project, after: Project, changed: tuple[str, ...]
) -> list[str]:
    """Check that every track outside the declared revision scope is unchanged."""
    mismatches: list[str] = []
    before_tracks = {track.id: track for track in before.sequence("main").tracks}
    after_tracks = {track.id: track for track in after.sequence("main").tracks}
    for track_id, track in before_tracks.items():
        if track_id in changed:
            continue
        if track_id not in after_tracks:
            mismatches.append(f"unrelated track missing: {track_id}")
        elif after_tracks[track_id] != track:
            mismatches.append(f"unrelated track changed: {track_id}")
    for track_id in after_tracks:
        if track_id not in before_tracks and track_id not in changed:
            mismatches.append(f"unrelated track added: {track_id}")
    return mismatches


def override_mismatches(project: Project) -> list[str]:
    """Check that the manual picture overrides are still present on their clips."""
    mismatches: list[str] = []
    expected = manual_override_pictures()
    found = {}
    for track in project.sequence("main").tracks:
        for clip in track.clips:
            if clip.id in expected:
                found[clip.id] = clip.picture
    for clip_id, picture in expected.items():
        if clip_id not in found:
            mismatches.append(f"override clip missing: {clip_id}")
        elif found[clip_id] != picture:
            mismatches.append(f"override picture changed: {clip_id}")
    return mismatches


def dependency_windows(name: str) -> dict[str, Any]:
    if name not in DEPENDENCY_WINDOWS:
        raise ValueError(f"Unknown revision: {name}")
    return {
        "video": [list(span) for span in DEPENDENCY_WINDOWS[name]["video"]],
        "audio": DEPENDENCY_WINDOWS[name]["audio"],
    }


def frame_in_windows(frame: int, windows: list[list[int]] | tuple[tuple[int, int], ...]) -> bool:
    return any(start <= frame < end for start, end in windows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Output directory for media and projects")
    parser.add_argument("--force", action="store_true", help="Regenerate existing files")
    args = parser.parse_args(argv)
    report = save_revisions(args.directory, force=args.force)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
