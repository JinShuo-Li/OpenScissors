"""Native scene engine tests: schema, evaluation, compile, render, studio, SDK."""

from __future__ import annotations

import hashlib
import io
import json
import math
import shutil
import subprocess
import threading
import time
import wave
import zipfile
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from pydantic import ValidationError

from openscissors.scene import builders as B
from openscissors.scene.compile import compile_scene
from openscissors.scene.deploy import (
    DirectoryQueueAdapter,
    HttpQueueAdapter,
    HttpQueueError,
    bundle_scene,
    execute_chunk_job,
    render_scene_chunks,
    verify_bundle,
)
from openscissors.scene.evaluate import (
    SceneEvaluator,
    capture_simulation_checkpoint,
    resolve_simulation_state,
    simulation_config_digest,
)
from openscissors.scene.media import AssetError
from openscissors.scene.render import (
    ScenePreview,
    render_audio,
    render_frames,
    render_overlay,
    render_still,
    render_video,
)
from openscissors.scene.schema import (
    Scene,
    canonical_scene_json,
    dump_scene,
    effective_metadata,
    load_scene,
    migrate_document,
    migrate_file,
    resolve_props,
    validate_scene,
)
from openscissors.scene.studio import ScenePlayer, SceneStudio

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "src" / "openscissors" / "scene" / "sdk"


def build_python_parity_mini_scene() -> Scene:
    return B.scene(
        "mini_card",
        title="Nested mini",
        width=320,
        height=180,
        fps=24,
        duration_in_frames=12,
        background="#112233",
        props={"label": B.prop("string", default="Inner")},
        layers=[
            B.solid("mini_bg", color="#0B1220"),
            B.card(
                "mini_panel",
                B.card_style(
                    box=(0.08, 0.12, 0.84, 0.76),
                    radius=0.04,
                    fill="#223344CC",
                    border="#AABBCCFF",
                    border_width=0.01,
                    lines=(
                        B.card_text(
                            "Nested",
                            size=0.12,
                            color="#FFFFFFFF",
                            weight="bold",
                            align="center",
                        ),
                    ),
                ),
            ),
            B.text(
                "mini_label",
                "{label}",
                box=B.box(0.1, 0.2, 0.8, 0.6),
                size=0.12,
                align="center",
                valign="middle",
            ),
        ],
    )


def build_python_parity_scene() -> Scene:
    return B.scene(
        "parity_all_layers",
        title="Parity fixture",
        folder="comps/tests",
        width=320,
        height=180,
        fps="30000/1001",
        duration_in_frames=24,
        background="#0A0A14",
        seed=42,
        props={
            "title": B.prop("string", default="Launch", description="Headline"),
            "accent": B.prop("color", default="#FF8800"),
            "count": B.prop("integer", default=3, minimum=1, maximum=10),
            "ratio": B.prop("number", default=0.5, minimum=0, maximum=1),
            "enabled": B.prop("boolean", default=True),
            "mode": B.prop("enum", default="fast", choices=("fast", "slow")),
            "payload": B.prop("object", default={}),
            "items": B.prop("array", default=[], item_type="string"),
            "out_width": B.prop("integer", default=640),
        },
        metadata=B.metadata(width="out_width"),
        assets=[
            B.asset("img", "media/still.png", label="Still"),
            B.asset("gif", "media/loop.gif", kind="animated_image", label="Loop"),
            B.asset(
                "vid",
                "media/clip.mp4",
                kind="video",
                fingerprint="a" * 64,
                label="Clip",
            ),
            B.asset("snd", "media/beat.wav", kind="audio", label="Beat"),
        ],
        layers=[
            B.solid(
                "bg",
                color=B.color_track(
                    [(0, "#000000"), (1, "#FFFFFF", "smooth")]
                ),
                transform=B.transform(
                    x=B.noise(
                        seed=3,
                        amplitude=0.01,
                        frequency=0.5,
                        octaves=2,
                        offset=0.2,
                    ),
                    y=B.random_value(
                        seed=4, minimum=0.48, maximum=0.52, every=2
                    ),
                    scale=B.track(
                        [
                            (0, 0.95, "linear"),
                            (
                                1,
                                1.05,
                                B.spring(
                                    stiffness=140,
                                    damping=16,
                                    mass=1,
                                    seconds=1.2,
                                    clamp=True,
                                ),
                            ),
                        ]
                    ),
                    rotation=0,
                    opacity=B.track(
                        [
                            (0, 0, "linear"),
                            (1, 1, B.bezier(x1=0.2, y1=0.0, x2=0.8, y2=1.0)),
                        ]
                    ),
                ),
            ),
            B.rect(
                "panel",
                box=B.box(0.05, 0.1, 0.4, 0.5),
                radius=0.05,
                fill=B.linear_gradient(
                    [(0, "#112233"), (1, "#445566")],
                    angle=45,
                    center=(0.5, 0.5),
                    radius=0.6,
                ),
                stroke=B.color_track(
                    [(0, "#FFFFFF"), (1, "#FF0000", "out")]
                ),
                stroke_width=0.01,
                from_frame=1,
                duration_in_frames=20,
                trim_start=1,
                transform=B.transform(
                    x=B.track(
                        [(0, 0.2, "linear"), (1, 0.8, "in-out")],
                        extrapolate="clamp",
                    ),
                    y=0.3,
                    scale=1.1,
                    rotation=0,
                    opacity=B.track(
                        [(0, 0.4), (1, 1)], extrapolate="linear"
                    ),
                ),
                mask=B.mask(
                    shape="ellipse",
                    x=0.5,
                    y=0.5,
                    width=B.track(
                        [(0, 0.3), (1, 0.6)], extrapolate="clamp"
                    ),
                    height=0.4,
                    feather=0.05,
                    invert=False,
                ),
                blend="multiply",
            ),
            B.ellipse(
                "orb",
                box=B.box(0.55, 0.15, 0.3, 0.3),
                fill=B.radial_gradient(
                    [(0, "#FFEEAA"), (1, "#FF5500")],
                    center=(0.4, 0.4),
                    radius=0.7,
                ),
                stroke="#FFFFFFFF",
                stroke_width=0.005,
                transform=B.transform(
                    x=0.7,
                    y=0.3,
                    scale=1,
                    rotation=B.track([(0, 0), (1, 360, "linear")]),
                    opacity=0.9,
                ),
                mask=B.mask(
                    shape="rectangle",
                    x=0.5,
                    y=0.5,
                    width=0.8,
                    height=0.8,
                    feather=0.01,
                    invert=True,
                ),
                blend="screen",
            ),
            B.path(
                "swoosh",
                "M 0 50 C 25 0 75 100 100 50 Z",
                box=B.box(0.1, 0.65, 0.4, 0.2),
                view_box=(0, 0, 100, 100),
                preserve_aspect=False,
                fill="#33CC99",
                stroke=B.color_track(
                    [(0, "#FFFFFF"), (1, "#00FFAA")]
                ),
                stroke_width=0.02,
                trim_start=0.1,
                trim_end=B.track(
                    [(0, 0.2, "linear"), (1, 1, "smooth")],
                    extrapolate="clamp",
                ),
                linecap="round",
                linejoin="bevel",
            ),
            B.svg(
                "badge",
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
                '<circle cx="5" cy="5" r="4" fill="#FFAA00"/></svg>',
                box=B.box(0.8, 0.7, 0.15, 0.15),
            ),
            B.card(
                "banner",
                B.card_style(
                    box=(0.1, 0.1, 0.5, 0.3),
                    radius=0.04,
                    fill="#223344CC",
                    gradient=("#112233", "#445566"),
                    border="#FFAA00FF",
                    border_width=0.01,
                    padding=0.04,
                    lines=(
                        B.card_text(
                            "Hello",
                            size=0.1,
                            color="#FFFFFF",
                            weight="bold",
                            align="center",
                            leading=1.1,
                        ),
                        B.card_text(
                            "World",
                            font_file="fonts/demo.ttf",
                            size=0.06,
                            color="#AABBCCDD",
                            align="right",
                        ),
                    ),
                ),
                from_frame=2,
                duration_in_frames=15,
            ),
            B.text(
                "title",
                "{title}",
                box=B.box(0.1, 0.4, 0.8, 0.2),
                font_family="DejaVu Sans",
                size=0.1,
                weight=700,
                italic=True,
                line_height=1.1,
                letter_spacing=0.02,
                color=B.color_track(
                    [(0, "#FFFFFF"), (1, "#FFAA00", "smooth")]
                ),
                align="center",
                valign="middle",
                wrap=True,
                fit="shrink",
                outline=0.005,
                outline_color="#000000",
                shadow=0.01,
                shadow_color="#00000080",
                transform=B.transform(
                    y=B.track(
                        [(0, 0.45, "linear"), (1, 0.55, "smooth")],
                        extrapolate="clamp",
                    )
                ),
            ),
            B.captions(
                "subs",
                [
                    B.caption(
                        "Hello captions",
                        0,
                        12,
                        font="DejaVu Sans",
                        size=0.06,
                        color="#FFFFFF",
                        weight=800,
                        italic=True,
                        underline=True,
                        strikeout=False,
                        spacing=0.01,
                        scale_x=100,
                        scale_y=100,
                        angle=1.5,
                        outline=0.003,
                        outline_color="#000000",
                        shadow=0.01,
                        shadow_color="#00000080",
                        box=True,
                        alignment=2,
                        position=(0.5, 0.8),
                        margin=0.04,
                        fade_ms=(2, 2),
                    ),
                    B.caption(
                        "你好，世界",
                        12,
                        22,
                        position=None,
                        margin=0.06,
                        fade_ms=(3, 3),
                    ),
                ],
                from_frame=1,
                duration_in_frames=22,
            ),
            B.image(
                "photo",
                "img",
                fit="cover",
                box=B.box(0.6, 0.1, 0.3, 0.4),
                interpolation="lanczos",
                transform=B.transform(x=0.7, y=0.3, scale=1),
                mask=B.mask(
                    shape="rectangle",
                    x=0.5,
                    y=0.5,
                    width=0.9,
                    height=0.9,
                    feather=0.02,
                ),
                blend="normal",
            ),
            B.animated_image(
                "loopgif",
                "gif",
                fit="contain",
                box=B.box(0.6, 0.5, 0.2, 0.2),
                loop=False,
                playback_rate=2,
            ),
            B.video(
                "clip",
                "vid",
                fit="stretch",
                box=B.box(0.05, 0.55, 0.3, 0.3),
                source_start="3/2",
                play_audio=False,
                volume=0.8,
                loop=True,
                sampling="blend",
                transform=B.transform(opacity=0.8),
            ),
            B.audio(
                "music",
                "snd",
                source_start=0.25,
                volume=0.5,
                fade_in_frames=2,
                fade_out_frames=3,
                from_frame=1,
                duration_in_frames=20,
                trim_start=1,
            ),
            B.chart(
                "bars",
                chart="bar",
                data=[
                    B.chart_point("A", 4, "#FF0000"),
                    B.chart_point("B", 7),
                ],
                box=B.box(0.1, 0.2, 0.3, 0.2),
                title="Revenue",
                colors=("#F3CB71", "#A9F2D4"),
                background="#00000000",
                axis=False,
                grid=True,
                show_values=True,
                font_family="DejaVu Sans",
                font_size=0.04,
                text_color="#FFFFFF",
                progress=B.track(
                    [(0, 0, "linear"), (1, 1, "smooth")],
                    extrapolate="clamp",
                ),
                max_value=10,
                padding=0.1,
            ),
            B.waveform(
                "wave",
                "snd",
                box=B.box(0.1, 0.6, 0.3, 0.1),
                color=B.color_track(
                    [(0, "#A9F2D4"), (1, "#F3CB71")]
                ),
                background="#00000000",
                bars=32,
                mode="full",
                window_seconds=0.5,
            ),
            B.spectrum(
                "spec",
                "snd",
                box=B.box(0.6, 0.6, 0.3, 0.1),
                color="#F3CB71",
                bands=16,
                window_seconds=0.1,
                scale="linear",
                min_db=-60,
            ),
            B.simulation(
                "sparks",
                seed=7,
                count=4,
                gravity=1.5,
                restitution=0.6,
                radius=0.02,
                color="#FFCC00",
                colors=["#FF0000", "#00FF00"],
                preroll=3,
            ),
            B.simulation(
                "sparks_ckpt",
                seed=8,
                count=2,
                checkpoint=B.simulation_checkpoint(
                    2,
                    [
                        B.particle_state(0.2, 0.3, 0.1, -0.2),
                        B.particle_state(0.7, 0.6, -0.1, 0.15),
                    ],
                    "a" * 64,
                ),
            ),
            B.group(
                "grp",
                [
                    B.rect(
                        "grp_rect",
                        box=B.box(0.2, 0.2, 0.1, 0.1),
                        fill="#123456",
                    ),
                    B.ellipse(
                        "grp_ellipse",
                        box=B.box(0.3, 0.3, 0.1, 0.1),
                        fill="#654321",
                    ),
                ],
                from_frame=1,
                trim_start=1,
            ),
            B.sequence(
                "seq",
                [
                    B.solid("seq_bg", color="#101010"),
                    B.text("seq_text", "Sequence", size=0.07),
                ],
                from_frame=1,
                duration_in_frames=10,
            ),
            B.loop(
                "loop",
                [B.rect("loop_box", box=B.box(0.4, 0.4, 0.1, 0.1), fill="#ABCDEF")],
                loop_duration_in_frames=4,
                times=2,
                from_frame=3,
                duration_in_frames=8,
            ),
            B.freeze(
                "freeze",
                [
                    B.ellipse(
                        "frozen",
                        box=B.box(0.5, 0.5, 0.1, 0.1),
                        fill="#FEDCBA",
                    )
                ],
                frame=2,
                from_frame=4,
                duration_in_frames=4,
            ),
            B.time_remap(
                "remap",
                [
                    B.rect(
                        "warped",
                        box=B.box(0.3, 0.5, 0.2, 0.1),
                        fill="#FF00FF",
                    )
                ],
                mapping=B.track(
                    [(0, 0, "linear"), (1, 4, "smooth")]
                ),
                from_frame=1,
                duration_in_frames=6,
            ),
            B.series(
                "series",
                [
                    B.series_entry(B.solid("item_a", color="#222222"), 3),
                    B.series_entry(
                        B.ellipse(
                            "item_b",
                            box=B.box(0.5, 0.5, 0.2, 0.2),
                            fill="#00AAFF",
                        ),
                        4,
                    ),
                ],
                from_frame=5,
            ),
            B.transition_series(
                "transitions",
                [
                    B.transition_series_entry(
                        B.rect(
                            "trans_a",
                            box=B.box(0.2, 0.2, 0.4, 0.4),
                            fill="#FF0000",
                        ),
                        5,
                        transition=B.transition(
                            kind="wipe",
                            duration_in_frames=2,
                            direction="right",
                            ease=B.spring(
                                stiffness=120,
                                damping=14,
                                mass=1,
                                seconds=0.5,
                                clamp=False,
                            ),
                            color="#FF0000",
                        ),
                    ),
                    B.transition_series_entry(
                        B.ellipse(
                            "trans_b",
                            box=B.box(0.4, 0.4, 0.4, 0.4),
                            fill="#00FF00",
                        ),
                        4,
                        transition=None,
                    ),
                ],
                from_frame=1,
            ),
            B.nested_scene(
                "nested",
                build_python_parity_mini_scene(),
                props={"label": "Inner world"},
                box=B.box(0.65, 0.65, 0.3, 0.3),
                fit="cover",
                transform=B.transform(
                    x=0.8, y=0.8, scale=1, rotation=0, opacity=0.95
                ),
                blend="normal",
                from_frame=2,
                duration_in_frames=10,
            ),
        ],
    )


def _node() -> str:
    return "node"


def emit_ts_parity_fixture() -> str:
    result = subprocess.run(
        [_node(), str(SDK / "emit-fixture.ts")],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_python_and_typescript_authoring_emit_same_record() -> None:
    python_json = canonical_scene_json(build_python_parity_scene())
    ts_json = emit_ts_parity_fixture()
    assert python_json == ts_json
    validated = validate_scene(json.loads(ts_json))
    assert len(list(validated.layers)) == 25
    assert len(validated.assets) == 4
    expected_kinds = {
        "solid",
        "rect",
        "ellipse",
        "path",
        "svg",
        "card",
        "text",
        "captions",
        "image",
        "animated_image",
        "video",
        "audio",
        "chart",
        "waveform",
        "spectrum",
        "simulation",
        "group",
        "sequence",
        "loop",
        "freeze",
        "time_remap",
        "series",
        "transition_series",
        "scene",
    }
    assert {layer.kind for layer in validated.layers} == expected_kinds


# ---------------------------------------------------------------------------
# Shared synthetic fixtures


def _write_png(
    path: Path,
    *,
    size: tuple[int, int] = (64, 36),
    color: tuple[int, int, int, int] = (255, 0, 0, 255),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, color).save(path)
    return path


def _write_wav(
    path: Path,
    *,
    seconds: float = 0.5,
    freq: float = 440.0,
    rate: int = 48000,
    ramp: bool = False,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = int(round(seconds * rate))
    samples = bytearray()
    for index in range(count):
        envelope = 1.0
        if ramp:
            envelope = 0.15 + 0.85 * (index / max(1, count - 1)) ** 2
        value = int(12000 * envelope * math.sin(2.0 * math.pi * freq * index / rate))
        samples.extend(int(value).to_bytes(2, "little", signed=True))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(samples))
    return path


def _ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _write_color_video(
    path: Path,
    *,
    colors: tuple[str, ...] = ("red", "lime", "blue", "white"),
    size: tuple[int, int] = (32, 24),
    fps: int = 4,
    audio: Path | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile_dir(path.parent) as work:
        for index, color in enumerate(colors):
            Image.new("RGB", size, color).save(work / f"frame_{index:04d}.png")
        args = [
            "-framerate",
            str(fps),
            "-start_number",
            "0",
            "-i",
            str(work / "frame_%04d.png"),
        ]
        if audio is not None:
            args += ["-i", str(audio)]
        args += [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
        ]
        if audio is not None:
            args += ["-c:a", "aac", "-shortest"]
        args += [str(path)]
        _ffmpeg(args)
    return path


class tempfile_dir:
    """Small deterministic temporary directory context usable inside tmp_path."""

    def __init__(self, parent: Path):
        self.parent = parent
        self.path: Path | None = None

    def __enter__(self) -> Path:
        self.path = self.parent / f"fixture-{hashlib.sha256(str(self.parent).encode()).hexdigest()[:8]}"
        if self.path.exists():
            shutil.rmtree(self.path)
        self.path.mkdir(parents=True)
        return self.path

    def __exit__(self, *exc) -> None:
        if self.path is not None and self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)


def _write_vfr_video(path: Path, *, size: tuple[int, int] = (32, 24)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile_dir(path.parent) as work:
        Image.new("RGB", size, "red").save(work / "red.png")
        Image.new("RGB", size, "blue").save(work / "blue.png")
        listing = work / "list.txt"
        listing.write_text(
            "\n".join(
                [
                    "file 'red.png'",
                    "duration 0.20",
                    "file 'blue.png'",
                    "duration 0.60",
                    "file 'blue.png'",
                ]
            )
            + "\n",
            encoding="utf8",
        )
        _ffmpeg(
            [
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(listing),
                "-fps_mode",
                "vfr",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ]
        )
    return path


def _pixel(scene: Scene, frame: int, x: int = 2, y: int = 2, **kwargs) -> tuple[int, ...]:
    with SceneEvaluator(scene, **kwargs) as evaluator:
        array = evaluator.frame(frame)
    return tuple(int(value) for value in array[y, x])


def _center_count(array: np.ndarray, threshold: int = 0) -> int:
    return int(np.count_nonzero(np.max(array[:, :, :3], axis=2) > threshold))


def _rgb_close(actual: tuple[int, ...], expected: tuple[int, ...], tolerance: int = 16) -> bool:
    return all(abs(actual[index] - expected[index]) <= tolerance for index in range(3))


# ---------------------------------------------------------------------------
# Schema, migration and timing


def test_schema_validation_roundtrip_migration_and_dynamic_metadata(tmp_path: Path) -> None:
    scene = B.scene(
        "schema_demo",
        title="Schema demo",
        folder="tests",
        width=64,
        height=48,
        fps="30000/1001",
        duration_in_frames=12,
        background="#102030",
        seed=17,
        props={
            "width": B.prop("integer", default=48, minimum=8),
            "height": B.prop("integer", default=32, minimum=8),
            "frame_rate": B.prop("number", default=24, minimum=1),
            "duration": B.prop("integer", default=8, minimum=1),
            "title": B.prop("string", default="Hello"),
            "accent": B.prop("color", default="#ff8800"),
            "enabled": B.prop("boolean", default=True),
            "mode": B.prop("enum", default="fast", choices=("fast", "slow")),
            "meta": B.prop("object", default={"nested": [1, True]}),
            "items": B.prop("array", default=[1, 2], item_type="integer"),
        },
        metadata=B.metadata(
            width="width",
            height="height",
            fps="frame_rate",
            duration_in_frames="duration",
        ),
        layers=[
            B.text(
                "title",
                "{title}",
                box=B.box(0.1, 0.1, 0.8, 0.4),
                color=B.color_track([(0, "#FFFFFF"), (4, "#FF0000")]),
            ),
            B.solid("fill", color="#112233", from_frame=2, duration_in_frames=4),
        ],
    )
    canonical = canonical_scene_json(scene)
    assert canonical == canonical_scene_json(validate_scene(json.loads(canonical)))
    path = tmp_path / "schema_demo.scene.json"
    dump_scene(scene, path)
    assert canonical_scene_json(load_scene(path)) == canonical
    assert "NaN" not in canonical and "Infinity" not in canonical

    resolved = resolve_props(
        scene,
        {"width": 40, "height": 30, "frame_rate": 15, "duration": 5, "mode": "slow"},
    )
    assert resolved["accent"] == "#FF8800"
    assert resolved["items"] == [1, 2]
    metadata = effective_metadata(
        scene,
        {"width": 40, "height": 30, "frame_rate": 15, "duration": 5},
    )
    assert metadata.width == 40
    assert metadata.height == 30
    assert metadata.fps == Fraction(15)
    assert metadata.duration_in_frames == 5
    with SceneEvaluator(
        scene,
        props={"width": 40, "height": 30, "frame_rate": 15, "duration": 5},
        root=tmp_path,
    ) as evaluator:
        assert (evaluator.width, evaluator.height) == (40, 30)
        assert evaluator.duration == 5
        assert evaluator.frame(4).shape == (30, 40, 4)
        with pytest.raises(ValueError):
            evaluator.frame(5)
    default_meta = effective_metadata(scene)
    assert (default_meta.width, default_meta.height, default_meta.duration_in_frames) == (
        48,
        32,
        8,
    )

    legacy = {
        "id": "legacy_demo",
        "width": 40,
        "height": 30,
        "fps": 25,
        "duration": 0.8,
        "props": {"label": "Hello", "tint": "#00ff00", "legacy_width": 64},
        "metadata": {"width_prop": "legacy_width", "duration_prop": "legacy_width"},
        "layers": [
            {"id": "bg", "type": "box", "offset": 0, "length": 5, "fill": "#112233"},
            {
                "id": "label",
                "type": "text",
                "text": "{label}",
                "offset": 1,
                "trim": 1,
                "color": {
                    "keys": [
                        {"frame": 0, "value": "#ffffff", "easing": "ease-in"},
                        {"frame": 5, "value": "#ff0000"},
                    ]
                },
            },
            {
                "id": "group",
                "type": "sequence",
                "offset": 0,
                "children": [
                    {
                        "id": "child",
                        "type": "ellipse",
                        "box": {"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2},
                    }
                ],
            },
        ],
    }
    migrated = validate_scene(legacy)
    assert migrated.schema_version == 1
    assert migrated.duration_in_frames == 20
    assert migrated.props["label"].type == "string"
    assert migrated.props["tint"].type == "color"
    assert migrated.props["legacy_width"].type == "integer"
    assert migrated.metadata.width == "legacy_width"
    assert migrated.layers[0].kind == "rect"
    assert migrated.layers[1].kind == "text"
    assert migrated.layers[1].from_frame == 1
    assert migrated.layers[1].trim_start == 1
    assert migrated.layers[1].color.kind == "color_track"
    assert migrated.layers[1].color.keys[0].at == 0
    assert migrated.layers[1].color.keys[0].ease == "in"
    assert migrated.layers[2].kind == "sequence"
    assert migrate_document(legacy)["schema_version"] == 1
    output = tmp_path / "migrated.scene.json"
    migrate_file(path, output)
    assert output.is_file()
    migrated_path = tmp_path / "legacy.scene.json"
    migrated_path.write_text(json.dumps(legacy), encoding="utf8")
    migrated_file = tmp_path / "legacy_out.scene.json"
    migrate_file(migrated_path, migrated_file)
    assert load_scene(migrated_file).schema_version == 1

    with pytest.raises(ValueError):
        validate_scene({"id": "future", "schema_version": 2, "layers": []})
    with pytest.raises(ValueError):
        validate_scene({"id": "bad_version", "schema_version": "1", "layers": []})
    with pytest.raises(ValidationError):
        B.scene("nan_box", layers=[B.rect("r", box={"x": float("nan")})])
    with pytest.raises(ValidationError):
        B.scene(
            "missing_meta_prop",
            metadata=B.metadata(width="absent"),
            layers=[],
        )
    with pytest.raises(ValidationError):
        B.scene(
            "wrong_meta_type",
            props={"w": B.prop("string", default="eight")},
            metadata=B.metadata(width="w"),
            layers=[],
        )
    with pytest.raises(ValidationError):
        B.scene("dup", layers=[B.solid("same"), B.solid("same")])
    with pytest.raises(ValidationError):
        B.scene(
            "unknown_asset",
            layers=[B.image("im", "missing")],
        )
    with pytest.raises(ValidationError):
        B.scene(
            "unknown_template",
            layers=[B.text("t", "{unknown}")],
        )
    assert resolve_props(scene)["enabled"] is True
    with pytest.raises(ValueError):
        resolve_props(scene, {"unknown": 1})
    with pytest.raises(ValueError):
        resolve_props(scene, {"mode": "medium"})
    with pytest.raises(ValueError):
        resolve_props(scene, {"width": 2})
    with pytest.raises(ValueError):
        resolve_props(scene, {"accent": "not-a-color"})
    required = B.scene(
        "required_demo",
        props={"must": B.prop("string", required=True)},
        layers=[],
    )
    with pytest.raises(ValueError):
        resolve_props(required)
    assert resolve_props(required, {"must": "present"}) == {"must": "present"}


def test_timing_sequences_offsets_clipping_negative_overlaps_final_frames() -> None:
    red, green, blue, yellow, white, black = (
        (255, 0, 0, 255),
        (0, 255, 0, 255),
        (0, 0, 255, 255),
        (255, 255, 0, 255),
        (255, 255, 255, 255),
        (0, 0, 0, 255),
    )
    base = dict(width=8, height=4, fps=30, background="#000000")

    negative = B.scene(
        "negative_offset",
        duration_in_frames=3,
        layers=[B.solid("neg", color="#FF0000", from_frame=-2, duration_in_frames=3)],
        **base,
    )
    assert _pixel(negative, 0) == red
    assert _pixel(negative, 1) == black
    with pytest.raises(ValueError):
        _pixel(negative, -1)
    with pytest.raises(ValueError):
        _pixel(negative, 3)

    half_open = B.scene(
        "half_open",
        duration_in_frames=4,
        layers=[B.solid("mid", color="#00FF00", from_frame=1, duration_in_frames=2)],
        **base,
    )
    assert [_pixel(half_open, frame) for frame in range(4)] == [black, green, green, black]

    sequence = B.scene(
        "sequence_trim_clip",
        duration_in_frames=4,
        layers=[
            B.sequence(
                "seq",
                [
                    B.solid(
                        "tracked",
                        color=B.color_track(
                            [
                                (0, "#FFFFFF"),
                                (1, "#FF0000"),
                                (2, "#00FF00"),
                                (3, "#0000FF"),
                            ]
                        ),
                    )
                ],
                from_frame=1,
                duration_in_frames=2,
                trim_start=1,
            )
        ],
        **base,
    )
    assert [_pixel(sequence, frame) for frame in range(4)] == [black, red, green, black]

    clipped_child = B.scene(
        "clipped_child",
        duration_in_frames=4,
        layers=[
            B.sequence(
                "seq",
                [B.solid("child", color="#FF0000", from_frame=0, duration_in_frames=1)],
                from_frame=1,
                duration_in_frames=3,
                trim_start=0,
            )
        ],
        **base,
    )
    assert [_pixel(clipped_child, frame) for frame in range(4)] == [black, red, black, black]

    leaf_trim = B.scene(
        "leaf_trim",
        duration_in_frames=4,
        layers=[
            B.solid(
                "tracked",
                color=B.color_track(
                    [(0, "#FFFFFF"), (1, "#FF0000"), (2, "#00FF00"), (3, "#0000FF")]
                ),
                from_frame=1,
                trim_start=1,
            )
        ],
        **base,
    )
    assert [_pixel(leaf_trim, frame) for frame in range(4)] == [black, red, green, blue]

    overlap = B.scene(
        "overlap",
        duration_in_frames=4,
        layers=[
            B.solid("under", color="#0000FF", from_frame=0, duration_in_frames=4),
            B.solid("over", color="#FFFF00", from_frame=1, duration_in_frames=2),
        ],
        **base,
    )
    assert [_pixel(overlap, frame) for frame in range(4)] == [blue, yellow, yellow, blue]

    final = B.scene(
        "final_frame",
        duration_in_frames=4,
        layers=[B.solid("last", color="#FFFFFF", from_frame=3, duration_in_frames=1)],
        **base,
    )
    assert _pixel(final, 3) == white
    with pytest.raises(ValueError):
        _pixel(final, 4)
    with pytest.raises(ValueError):
        _pixel(final, -1)

    short = B.scene(
        "single_frame",
        duration_in_frames=1,
        layers=[B.solid("only", color="#FF0000")],
        **base,
    )
    assert _pixel(short, 0) == red
    with pytest.raises(ValueError):
        _pixel(short, 1)


def test_series_loops_freeze_trims_time_remap_transitions() -> None:
    red, green, blue, black = (
        (255, 0, 0, 255),
        (0, 255, 0, 255),
        (0, 0, 255, 255),
        (0, 0, 0, 255),
    )
    base = dict(width=8, height=4, fps=30, background="#000000")

    series_scene = B.scene(
        "series_demo",
        duration_in_frames=6,
        layers=[
            B.series(
                "series",
                [
                    B.series_entry(B.solid("a", color="#FF0000"), 2),
                    B.series_entry(B.solid("b", color="#00FF00"), 3),
                ],
                from_frame=0,
            )
        ],
        **base,
    )
    assert [_pixel(series_scene, frame) for frame in range(6)] == [
        red,
        red,
        green,
        green,
        green,
        black,
    ]

    loop_scene = B.scene(
        "loop_demo",
        duration_in_frames=7,
        layers=[
            B.loop(
                "loop",
                [B.solid("l", color=B.color_track([(0, "#FF0000"), (1, "#00FF00")]))],
                loop_duration_in_frames=2,
            )
        ],
        **base,
    )
    assert [_pixel(loop_scene, frame) for frame in range(7)] == [
        red,
        green,
        red,
        green,
        red,
        green,
        red,
    ]
    limited = B.scene(
        "loop_limited",
        duration_in_frames=6,
        layers=[
            B.loop(
                "loop",
                [B.solid("l", color=B.color_track([(0, "#FF0000"), (1, "#00FF00")]))],
                loop_duration_in_frames=2,
                times=2,
                from_frame=1,
            )
        ],
        **base,
    )
    assert [_pixel(limited, frame) for frame in range(6)] == [
        black,
        red,
        green,
        red,
        green,
        black,
    ]

    freeze_scene = B.scene(
        "freeze_demo",
        duration_in_frames=5,
        layers=[
            B.freeze(
                "freeze",
                [
                    B.solid(
                        "track",
                        color=B.color_track(
                            [(0, "#0000FF"), (2, "#00FF00"), (4, "#FF0000")]
                        ),
                    )
                ],
                frame=2,
                from_frame=1,
                duration_in_frames=3,
            )
        ],
        **base,
    )
    assert [_pixel(freeze_scene, frame) for frame in range(5)] == [
        black,
        green,
        green,
        green,
        black,
    ]

    remap_scene = B.scene(
        "remap_demo",
        duration_in_frames=4,
        layers=[
            B.time_remap(
                "remap",
                [
                    B.solid(
                        "tracked",
                        color=B.color_track(
                            [(0, "#FF0000"), (1, "#00FF00"), (2, "#0000FF")]
                        ),
                    )
                ],
                mapping=B.track([(0, 0), (2, 2), (3, 0)]),
            )
        ],
        **base,
    )
    assert [_pixel(remap_scene, frame) for frame in range(4)] == [red, green, blue, red]

    trimmed_group = B.scene(
        "trimmed_group",
        duration_in_frames=2,
        layers=[
            B.group(
                "group",
                [
                    B.solid(
                        "tracked",
                        color=B.color_track(
                            [(0, "#FF0000"), (1, "#00FF00"), (2, "#0000FF")]
                        ),
                    )
                ],
                trim_start=1,
            )
        ],
        **base,
    )
    assert [_pixel(trimmed_group, frame) for frame in range(2)] == [green, blue]

    transition_scene = B.scene(
        "transition_demo",
        duration_in_frames=6,
        layers=[
            B.transition_series(
                "transitions",
                [
                    B.transition_series_entry(
                        B.solid("incoming_red", color="#FF0000"),
                        4,
                        transition=B.transition(kind="dissolve", duration_in_frames=2),
                    ),
                    B.transition_series_entry(B.solid("incoming_blue", color="#0000FF"), 4),
                ],
            )
        ],
        **base,
    )
    assert _pixel(transition_scene, 0) == red
    blended = _pixel(transition_scene, 3)
    assert blended[0] > 80 and blended[2] > 80
    assert blended != red and blended != blue
    assert _pixel(transition_scene, 5) == blue

    wipe_scene = B.scene(
        "wipe_demo",
        width=8,
        height=4,
        fps=30,
        background="#000000",
        duration_in_frames=6,
        layers=[
            B.transition_series(
                "wipe",
                [
                    B.transition_series_entry(
                        B.solid("red", color="#FF0000"),
                        4,
                        transition=B.transition(
                            kind="wipe",
                            direction="left",
                            duration_in_frames=2,
                            ease="linear",
                        ),
                    ),
                    B.transition_series_entry(B.solid("blue", color="#0000FF"), 4),
                ],
            )
        ],
    )
    with SceneEvaluator(wipe_scene) as evaluator:
        array = evaluator.frame(3)
    assert _rgb_close(tuple(int(v) for v in array[2, 0]), blue)
    assert _rgb_close(tuple(int(v) for v in array[2, 7]), red)


def test_design_typography_paths_svg_gradients_masks_blending(tmp_path: Path) -> None:
    from openscissors.animation import Bezier, Spring, ease
    from openscissors.scene.anim import evaluate_number

    linear = B.track([(0, 0.0), (10, 100.0)])
    eased = B.track([(0, 0.0, "in"), (10, 100.0)])
    bezier_track = B.track([(0, 0.0, B.bezier(x1=0.2, y1=0.0, x2=0.8, y2=1.0)), (10, 100.0)])
    spring_track = B.track(
        [(0, 0.0, B.spring(stiffness=200, damping=20, seconds=0.5)), (10, 100.0)]
    )
    fps = Fraction(30)
    assert evaluate_number(linear, 5, fps) == pytest.approx(50.0)
    assert evaluate_number(eased, 5, fps) == pytest.approx(12.5)
    assert evaluate_number(eased, 4, fps) < evaluate_number(linear, 4, fps)
    assert 0.0 < evaluate_number(bezier_track, 3, fps) < 100.0
    assert math.isfinite(evaluate_number(spring_track, 5, fps))
    assert isinstance(ease(0.5, Bezier(x1=0.2, y1=0.0, x2=0.8, y2=1.0)), float)
    assert isinstance(ease(0.5, Spring(stiffness=200, damping=20)), float)
    noise = B.noise(seed=7, frequency=2.0, octaves=3)
    random = B.random_value(seed=7, every=2)
    assert evaluate_number(noise, 3, fps, seed=1) == evaluate_number(noise, 3, fps, seed=1)
    assert evaluate_number(noise, 3, fps, seed=1) != evaluate_number(noise, 3, fps, seed=2)
    assert evaluate_number(random, 0, fps) == evaluate_number(random, 1, fps)
    assert evaluate_number(random, 0, fps) != evaluate_number(random, 2, fps)

    color_track_scene = B.scene(
        "color_track",
        width=16,
        height=8,
        fps=30,
        duration_in_frames=11,
        background="#000000",
        layers=[
            B.solid(
                "color",
                color=B.color_track([(0, "#FF0000"), (10, "#0000FF")]),
            )
        ],
    )
    start = _pixel(color_track_scene, 0)
    middle = _pixel(color_track_scene, 5)
    assert _rgb_close(start, (255, 0, 0, 255))
    assert _rgb_close(middle, (128, 0, 128, 255), tolerance=8)

    typography = B.scene(
        "typography",
        width=96,
        height=54,
        fps=30,
        duration_in_frames=4,
        background="#000000",
        props={
            "title": B.prop("string", default="Hello World"),
            "accent": B.prop("color", default="#FFFFFF"),
        },
        layers=[
            B.text(
                "title",
                "{title}",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                font_family="NoSuchFamilyXYZ",
                size=0.22,
                weight=700,
                italic=True,
                color=B.color_track([(0, "#FFFFFF"), (3, "#FFCC00")]),
                align="center",
                valign="middle",
                outline=0.02,
                outline_color="#000000",
                shadow=0.03,
                shadow_color="#00000080",
                fit="shrink",
            ),
            B.card(
                "card",
                B.card_style(
                    box=(0.05, 0.05, 0.3, 0.2),
                    radius=0.02,
                    fill="#112233CC",
                    border="#FF8800",
                    border_width=0.004,
                    lines=(B.card_text("CARD", size=0.06, color="#FFFFFF"),),
                ),
            ),
        ],
    )
    with SceneEvaluator(typography, root=tmp_path) as evaluator:
        array = evaluator.frame(1)
    assert _center_count(array) > 50
    assert len(_pixel(typography, 0)) == 4
    typography_prop = B.scene(
        "typography_prop",
        width=96,
        height=54,
        fps=30,
        duration_in_frames=3,
        background="#000000",
        props={"title": B.prop("string", default="Hello World")},
        layers=[
            B.text(
                "title",
                "{title}",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                size=0.22,
                color="#FFFFFF",
                align="left",
            )
        ],
    )
    with SceneEvaluator(typography_prop, props={"title": "Hello World"}, root=tmp_path) as one:
        first_text = one.frame(0)
    with SceneEvaluator(typography_prop, props={"title": "Hi"}, root=tmp_path) as two:
        second_text = two.frame(0)
    assert not np.array_equal(first_text, second_text)
    with pytest.raises(ValueError):
        _pixel(
            B.scene(
                "missing_font",
                width=32,
                height=24,
                duration_in_frames=1,
                background="#000000",
                layers=[B.text("t", "Missing", font_file="missing.ttf")],
            ),
            0,
            root=tmp_path,
        )

    path_scene = B.scene(
        "paths",
        width=64,
        height=64,
        fps=30,
        duration_in_frames=11,
        background="#000000",
        layers=[
            B.path(
                "stroke",
                "M 10 10 L 90 10 L 90 90 Z",
                box=B.box(0.05, 0.05, 0.9, 0.9),
                stroke="#00FF00",
                stroke_width=0.03,
                trim_end=B.track([(0, 0.0), (10, 1.0)]),
            ),
            B.path(
                "filled",
                "M 10 85 L 45 55 L 80 85 Z",
                box=B.box(0.1, 0.35, 0.8, 0.5),
                view_box=(0.0, 0.0, 100.0, 100.0),
                fill=B.radial_gradient(
                    [(0, "#FFFF00"), (1, "#FF0000")],
                    center=(0.5, 0.5),
                    radius=0.6,
                ),
                stroke=None,
            ),
        ],
    )
    with SceneEvaluator(path_scene) as evaluator:
        p0 = evaluator.frame(0)
        p5 = evaluator.frame(5)
        p10 = evaluator.frame(10)
    assert _center_count(p0) < _center_count(p5) < _center_count(p10)
    assert np.any(p10[:, :, 0] > 200) and np.any(p10[:, :, 1] > 80)

    svg_scene = B.scene(
        "svg_shapes",
        width=64,
        height=36,
        duration_in_frames=1,
        background="#000000",
        layers=[
            B.svg(
                "svg",
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
                '<rect x="5" y="5" width="40" height="90" fill="#00FF00"/>'
                '<circle cx="75" cy="50" r="20" fill="#0000FF"/></svg>',
                box=B.box(0.0, 0.0, 1.0, 1.0),
            ),
            B.rect(
                "gradient_rect",
                box=B.box(0.05, 0.05, 0.3, 0.9),
                radius=0.1,
                fill=B.linear_gradient(
                    [(0.0, "#FF0000"), (0.5, "#00FF00"), (1.0, "#0000FF")],
                    angle=0.0,
                ),
                stroke="#FFFFFF",
                stroke_width=0.01,
            ),
            B.ellipse(
                "ellipse",
                box=B.box(0.6, 0.2, 0.3, 0.6),
                fill="#FF00FF",
            ),
        ],
    )
    with SceneEvaluator(svg_scene) as evaluator:
        svg_array = evaluator.frame(0)
    assert svg_array[18, 25, 1] > 150
    assert svg_array[18, 48, 2] > 150
    assert _center_count(svg_array) > 100

    transforms = B.scene(
        "transforms",
        width=64,
        height=36,
        fps=30,
        duration_in_frames=11,
        background="#000000",
        layers=[
            B.rect(
                "moving",
                box=B.box(0.1, 0.25, 0.25, 0.5),
                fill="#00FF00",
                transform=B.transform(
                    x=B.track([(0, 0.25), (10, 0.75)]),
                    scale=B.track([(0, 0.8), (10, 1.2)]),
                    rotation=B.track([(0, 0.0), (10, 0.25)]),
                    opacity=B.track([(0, 0.3), (10, 1.0)]),
                ),
            )
        ],
    )
    with SceneEvaluator(transforms) as evaluator:
        t0 = evaluator.frame(0)
        t10 = evaluator.frame(10)
    assert not np.array_equal(t0, t10)
    assert t0[:, :, 1].max() < t10[:, :, 1].max()

    masked = B.scene(
        "masks",
        width=64,
        height=36,
        duration_in_frames=1,
        background="#000000",
        layers=[
            B.solid(
                "masked",
                color="#FF0000",
                mask=B.mask(shape="ellipse", x=0.5, y=0.5, width=0.5, height=0.7),
            )
        ],
    )
    inverted = B.scene(
        "masked_inverted",
        width=64,
        height=36,
        duration_in_frames=1,
        background="#000000",
        layers=[
            B.solid(
                "masked",
                color="#FF0000",
                mask=B.mask(
                    shape="ellipse",
                    x=0.5,
                    y=0.5,
                    width=0.5,
                    height=0.7,
                    invert=True,
                ),
            )
        ],
    )
    with SceneEvaluator(masked) as evaluator:
        masked_frame = evaluator.frame(0)
    with SceneEvaluator(inverted) as evaluator:
        inverted_frame = evaluator.frame(0)
    assert masked_frame[18, 32, 0] > 200
    assert masked_frame[18, 1, 0] == 0
    assert inverted_frame[18, 32, 0] == 0
    assert inverted_frame[18, 1, 0] > 200

    blend_scene = B.scene(
        "blends",
        width=8,
        height=4,
        duration_in_frames=1,
        background="#000000",
        layers=[
            B.solid("under", color="#808080"),
            B.rect("over", box=B.box(0.0, 0.0, 1.0, 1.0), fill="#808080", blend="multiply"),
        ],
    )
    screen_scene = blend_scene.model_copy(
        update={
            "layers": (
                B.solid("under", color="#808080"),
                B.rect(
                    "over",
                    box=B.box(0.0, 0.0, 1.0, 1.0),
                    fill="#808080",
                    blend="screen",
                ),
            )
        }
    )
    add_scene = blend_scene.model_copy(
        update={
            "layers": (
                B.solid("under", color="#404040"),
                B.rect(
                    "over",
                    box=B.box(0.0, 0.0, 1.0, 1.0),
                    fill="#404040",
                    blend="add",
                ),
            )
        }
    )
    normal_scene = B.scene(
        "normal",
        width=8,
        height=4,
        duration_in_frames=1,
        background="#000000",
        layers=[B.solid("under", color="#808080")],
    )
    assert _pixel(blend_scene, 0)[0] < _pixel(normal_scene, 0)[0]
    assert _pixel(screen_scene, 0)[0] > _pixel(normal_scene, 0)[0]
    assert _pixel(add_scene, 0)[0] > 96

    deterministic = _pixel(typography, 1, root=tmp_path)
    assert _pixel(typography, 1, root=tmp_path) == deterministic



def test_bilingual_titles_aspect_ratios_font_fallback_missing_font(tmp_path: Path) -> None:
    bilingual = B.scene(
        "bilingual",
        width=112,
        height=63,
        fps=30,
        duration_in_frames=8,
        background="#000000",
        layers=[
            B.text(
                "latin_cyrillic",
                "Hello Привет",
                box=B.box(0.04, 0.08, 0.92, 0.3),
                font_family="DejaVu Sans",
                size=0.18,
                weight=700,
                color="#FFFFFF",
                align="center",
                valign="middle",
                outline=0.01,
                outline_color="#000000",
            ),
            B.text(
                "cjk",
                "你好，世界",
                box=B.box(0.04, 0.38, 0.92, 0.25),
                font_family="MissingCJKFamily",
                size=0.16,
                color="#FFD166",
                align="center",
                valign="middle",
                wrap=False,
            ),
            B.captions(
                "subtitles",
                [
                    B.caption(
                        "Hello world",
                        0,
                        3,
                        font="Arial",
                        size=0.07,
                        color="#FFFFFF",
                        position=(0.5, 0.85),
                        fade_ms=(40, 40),
                    ),
                    B.caption(
                        "你好，世界",
                        3,
                        6,
                        font="Arial",
                        size=0.07,
                        color="#A9F2D4",
                        position=(0.5, 0.85),
                    ),
                ],
            ),
        ],
    )
    with SceneEvaluator(bilingual, root=tmp_path) as evaluator:
        frames = [evaluator.frame(frame) for frame in range(8)]
    for frame in frames:
        assert frame.shape == (63, 112, 4)
    title_pixels = [
        int(np.count_nonzero(np.max(frame[:38, :, :3], axis=2) > 10)) for frame in frames
    ]
    assert all(count > 20 for count in title_pixels)
    caption_counts = [
        int(np.count_nonzero(np.max(frame[42:, :, :3], axis=2) > 10)) for frame in frames
    ]
    assert caption_counts[0] == 0 and caption_counts[1] > 0 and caption_counts[2] > 0
    assert caption_counts[3] > 0 and caption_counts[5] > 0
    assert caption_counts[6] == 0
    assert not np.array_equal(frames[0], frames[2])
    assert _center_count(frames[6]) < _center_count(frames[2])

    ratios = [(96, 54), (54, 96), (80, 80), (120, 60), (60, 120), (108, 108)]
    for width, height in ratios:
        scene = B.scene(
            f"aspect_{width}_{height}",
            width=width,
            height=height,
            fps=30,
            duration_in_frames=2,
            background="#000000",
            layers=[
                B.rect("panel", box=B.box(0.25, 0.25, 0.5, 0.5), fill="#112244"),
                B.text(
                    "label",
                    "Bilingual 双語",
                    box=B.box(0.1, 0.4, 0.8, 0.2),
                    size=0.1,
                    color="#FFFFFF",
                    align="center",
                    valign="middle",
                    fit="shrink",
                ),
            ],
        )
        with SceneEvaluator(scene, root=tmp_path) as evaluator:
            array = evaluator.frame(0)
        assert array.shape == (height, width, 4)
        center = tuple(int(v) for v in array[height // 2, width // 2])
        corner = tuple(int(v) for v in array[1, 1])
        assert center[2] > 40 and center[0] > 40
        assert corner[0] == 0 and corner[1] == 0 and corner[2] == 0
        assert _center_count(array) > width * height // 5
        with SceneEvaluator(scene, width=48, height=32) as resized:
            assert resized.frame(0).shape == (32, 48, 4)

    invalid_font = B.scene(
        "invalid_font",
        width=40,
        height=24,
        duration_in_frames=1,
        background="#000000",
        layers=[B.text("title", "Hello", font_file="broken.ttf")],
    )
    (tmp_path / "broken.ttf").write_bytes(b"not a font")
    with pytest.raises(ValueError, match="Invalid font file"):
        _pixel(invalid_font, 0, root=tmp_path)
    escaping_font = B.scene(
        "escaping_font",
        width=40,
        height=24,
        duration_in_frames=1,
        background="#000000",
        layers=[B.text("title", "Hello", font_file="../outside.ttf")],
    )
    with pytest.raises(ValueError, match="escapes"):
        _pixel(escaping_font, 0, root=tmp_path)


def _make_media_assets(root: Path) -> dict[str, Path]:
    paths = {}
    image = Image.new("RGBA", (16, 12), (0, 0, 0, 0))
    for y in range(6):
        for x in range(16):
            image.putpixel((x, y), (255, 0, 0, 255))
    paths["image"] = root / "assets" / "image.png"
    paths["image"].parent.mkdir(parents=True, exist_ok=True)
    image.save(paths["image"])

    gif_frames = [Image.new("RGB", (12, 8), "red"), Image.new("RGB", (12, 8), "lime")]
    paths["gif"] = root / "assets" / "anim.gif"
    gif_frames[0].save(
        paths["gif"],
        save_all=True,
        append_images=gif_frames[1:],
        duration=100,
        loop=0,
    )
    paths["audio"] = _write_wav(root / "assets" / "tone.wav", seconds=0.5, freq=437.0)
    paths["ramp"] = _write_wav(
        root / "assets" / "ramp.wav", seconds=0.5, freq=437.0, ramp=True
    )
    paths["video"] = _write_color_video(
        root / "assets" / "clip.mp4",
        colors=("red", "lime", "blue", "white"),
        fps=4,
    )
    paths["vfr"] = _write_vfr_video(root / "assets" / "vfr.mp4")
    paths["muxed"] = _write_color_video(
        root / "assets" / "muxed.mp4",
        colors=("red", "lime"),
        fps=4,
        audio=paths["audio"],
    )
    return paths


def _dominant(pixel: tuple[int, ...], channel: int) -> bool:
    others = [pixel[index] for index in range(3) if index != channel]
    return pixel[channel] > max(others) + 35


def test_media_assets_sync_audio_waveform_spectrum_vfr_gif_errors_cancel(
    tmp_path: Path,
) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is required for media decoding tests")
    paths = _make_media_assets(tmp_path)
    assert all(path.is_file() and path.stat().st_size > 0 for path in paths.values())
    assets = [
        B.asset("img", "assets/image.png", kind="image"),
        B.asset("gif", "assets/anim.gif", kind="animated_image"),
        B.asset("wav", "assets/tone.wav", kind="audio"),
        B.asset("ramp", "assets/ramp.wav", kind="audio"),
        B.asset("vid", "assets/clip.mp4", kind="video"),
        B.asset("vfr", "assets/vfr.mp4", kind="video"),
        B.asset("muxed", "assets/muxed.mp4", kind="video"),
    ]

    image_scene = B.scene(
        "image_scene",
        width=32,
        height=24,
        duration_in_frames=1,
        background="#000000",
        assets=assets,
        layers=[B.image("picture", "img", fit="stretch", box=B.box(0.25, 0.25, 0.5, 0.5))],
    )
    with SceneEvaluator(image_scene, root=tmp_path) as evaluator:
        array = evaluator.frame(0)
    assert array[2, 2, 3] == 255 and array[2, 2, 0] == 0
    assert array[8, 16, 0] > 200 and _dominant(tuple(array[8, 16]), 0)
    assert array[20, 16, 0] == 0

    gif_scene = B.scene(
        "gif_scene",
        width=24,
        height=16,
        fps=10,
        duration_in_frames=4,
        background="#000000",
        assets=assets,
        layers=[
            B.animated_image(
                "anim",
                "gif",
                box=B.box(0.0, 0.0, 1.0, 1.0),
                loop=True,
                playback_rate=1.0,
            )
        ],
    )
    with SceneEvaluator(gif_scene, root=tmp_path) as evaluator:
        gif_frames = [evaluator.frame(frame) for frame in range(4)]
    assert _dominant(tuple(gif_frames[0][8, 12]), 0)
    assert _dominant(tuple(gif_frames[1][8, 12]), 1)
    assert _dominant(tuple(gif_frames[2][8, 12]), 0)

    video_scene = B.scene(
        "video_scene",
        width=32,
        height=24,
        fps=4,
        duration_in_frames=4,
        background="#000000",
        assets=assets,
        layers=[B.video("clip", "vid", box=B.box(0.0, 0.0, 1.0, 1.0), source_start=0)],
    )
    with SceneEvaluator(video_scene, root=tmp_path) as evaluator:
        video_frames = [evaluator.frame(frame) for frame in range(4)]
    assert _dominant(tuple(video_frames[0][12, 16]), 0)
    assert _dominant(tuple(video_frames[1][12, 16]), 1)
    assert _dominant(tuple(video_frames[2][12, 16]), 2)
    assert min(video_frames[3][12, 16, :3]) > 170
    assert not np.array_equal(video_frames[0], video_frames[1])

    offset_scene = B.scene(
        "video_offset",
        width=32,
        height=24,
        fps=4,
        duration_in_frames=1,
        background="#000000",
        assets=assets,
        layers=[
            B.video(
                "clip",
                "vid",
                box=B.box(0.0, 0.0, 1.0, 1.0),
                source_start="1/4",
                sampling="blend",
            )
        ],
    )
    assert _dominant(_pixel(offset_scene, 0, 16, 12, root=tmp_path), 1)
    blended_scene = B.scene(
        "video_blend",
        width=32,
        height=24,
        fps=8,
        duration_in_frames=2,
        background="#000000",
        assets=assets,
        layers=[
            B.video(
                "clip",
                "vid",
                box=B.box(0.0, 0.0, 1.0, 1.0),
                sampling="blend",
            )
        ],
    )
    nearest_scene = blended_scene.model_copy(
        update={
            "layers": (
                B.video(
                    "clip",
                    "vid",
                    box=B.box(0.0, 0.0, 1.0, 1.0),
                    sampling="nearest",
                ),
            )
        }
    )
    with SceneEvaluator(blended_scene, root=tmp_path) as evaluator:
        blended_pixel = tuple(int(v) for v in evaluator.frame(1)[12, 16])
    with SceneEvaluator(nearest_scene, root=tmp_path) as evaluator:
        nearest_pixel = tuple(int(v) for v in evaluator.frame(1)[12, 16])
    assert blended_pixel != nearest_pixel

    vfr_scene = B.scene(
        "vfr_scene",
        width=32,
        height=24,
        duration_in_frames=1,
        background="#000000",
        assets=assets,
        layers=[
            B.video(
                "vfr",
                "vfr",
                box=B.box(0.0, 0.0, 1.0, 1.0),
                source_start="1/20",
            )
        ],
    )
    assert _dominant(_pixel(vfr_scene, 0, 16, 12, root=tmp_path), 0)
    vfr_later = vfr_scene.model_copy(
        update={
            "layers": (
                B.video(
                    "vfr",
                    "vfr",
                    box=B.box(0.0, 0.0, 1.0, 1.0),
                    source_start="2/5",
                ),
            )
        }
    )
    assert _dominant(_pixel(vfr_later, 0, 16, 12, root=tmp_path), 2)

    waveform_full = B.scene(
        "waveform_full",
        width=64,
        height=36,
        fps=10,
        duration_in_frames=2,
        background="#000000",
        assets=assets,
        layers=[
            B.waveform(
                "wave",
                "wav",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                color="#A9F2D4",
                mode="full",
                bars=32,
            )
        ],
    )
    with SceneEvaluator(waveform_full, root=tmp_path) as evaluator:
        full_wave = evaluator.frame(0)
    assert _center_count(full_wave) > 20
    waveform_window = B.scene(
        "waveform_window",
        width=64,
        height=36,
        fps=10,
        duration_in_frames=5,
        background="#000000",
        assets=assets,
        layers=[
            B.waveform(
                "wave",
                "ramp",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                color="#A9F2D4",
                mode="window",
                window_seconds=0.05,
                bars=32,
            ),
            B.spectrum(
                "spec",
                "wav",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                color="#F3CB71",
                bands=16,
                window_seconds=0.08,
            ),
        ],
    )
    with SceneEvaluator(waveform_window, root=tmp_path) as evaluator:
        window_frames = [evaluator.frame(frame) for frame in range(5)]
    assert all(_center_count(frame) > 20 for frame in window_frames)
    assert not np.array_equal(window_frames[0], window_frames[4])

    spectrum_only = B.scene(
        "spectrum_only",
        width=64,
        height=36,
        fps=10,
        duration_in_frames=2,
        background="#000000",
        assets=assets,
        layers=[
            B.spectrum(
                "spec",
                "wav",
                box=B.box(0.05, 0.1, 0.9, 0.8),
                color="#F3CB71",
                bands=16,
                scale="log",
                window_seconds=0.08,
            )
        ],
    )
    with SceneEvaluator(spectrum_only, root=tmp_path) as evaluator:
        spectrum_frame = evaluator.frame(0)
    assert _center_count(spectrum_frame) > 20

    sync_scene = B.scene(
        "audio_sync",
        width=32,
        height=24,
        fps=Fraction(30000, 1001),
        duration_in_frames=12,
        background="#000000",
        assets=assets,
        layers=[
            B.sequence(
                "sequence",
                [
                    B.audio(
                        "music",
                        "wav",
                        source_start="1/4",
                        volume=0.5,
                        fade_in_frames=2,
                        fade_out_frames=3,
                        trim_start=2,
                    )
                ],
                from_frame=1,
                duration_in_frames=6,
            ),
            B.video(
                "video_audio",
                "muxed",
                from_frame=2,
                duration_in_frames=4,
                play_audio=True,
                volume=0.25,
            ),
            B.video(
                "video_muted",
                "muxed",
                from_frame=7,
                duration_in_frames=2,
                play_audio=False,
            ),
        ],
    )
    compiled = compile_scene(
        sync_scene,
        root=tmp_path,
        media_dir="sync-media",
        include_visual=False,
        include_audio=True,
    )
    audio_tracks = [track for track in compiled.project.sequence("main").tracks if track.kind == "audio"]
    audio_clips = [clip for track in audio_tracks for clip in track.clips]
    assert len(audio_clips) == 2
    music_clip = next(clip for clip in audio_clips if clip.span.start == 1)
    assert music_clip.span.end == 6
    fps = Fraction(30000, 1001)
    assert music_clip.source_in == Fraction(1, 4) + Fraction(2, 1) / fps
    assert music_clip.mix is not None
    assert music_clip.mix.fade_in == 2 and music_clip.mix.fade_out == 3
    video_clip = next(clip for clip in audio_clips if clip.span.start == 2)
    assert video_clip.span.end == 6
    assert video_clip.source_in == Fraction(0)
    assert compiled.report()["project_assets"] == len(compiled.project.assets)
    assert any("audio" in item["reason"] for item in compiled.report()["layers"])

    missing = B.scene(
        "missing_asset",
        width=16,
        height=16,
        duration_in_frames=1,
        assets=[B.asset("img", "missing.png", kind="image")],
        layers=[B.image("picture", "img")],
    )
    with SceneEvaluator(missing, root=tmp_path) as evaluator:
        with pytest.raises(AssetError, match="Missing scene asset"):
            evaluator.validate_assets()
    wrong_fingerprint = B.scene(
        "wrong_fingerprint",
        width=16,
        height=16,
        duration_in_frames=1,
        assets=[
            B.asset("img", "assets/image.png", kind="image", fingerprint="0" * 64)
        ],
        layers=[B.image("picture", "img")],
    )
    with pytest.raises(AssetError, match="fingerprint mismatch"):
        _pixel(wrong_fingerprint, 0, root=tmp_path)
    gif_as_image = B.scene(
        "gif_as_image",
        width=16,
        height=16,
        duration_in_frames=1,
        assets=[B.asset("img", "assets/anim.gif", kind="image")],
        layers=[B.image("picture", "img")],
    )
    with pytest.raises(AssetError, match="animated_image"):
        _pixel(gif_as_image, 0, root=tmp_path)
    corrupt = tmp_path / "assets" / "corrupt.png"
    corrupt.write_bytes(b"not an image")
    corrupt_scene = B.scene(
        "corrupt",
        width=16,
        height=16,
        duration_in_frames=1,
        assets=[B.asset("img", "assets/corrupt.png", kind="image")],
        layers=[B.image("picture", "img")],
    )
    with pytest.raises(AssetError):
        _pixel(corrupt_scene, 0, root=tmp_path)
    with pytest.raises(ValidationError):
        B.asset("escape", "../outside.png", kind="image")
    escape_root = tmp_path / "escape_project"
    (escape_root / "assets").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-asset.png"
    _write_png(outside, size=(8, 8))
    link = escape_root / "assets" / "link.png"
    if not link.exists():
        link.symlink_to(outside)
    symlink_scene = B.scene(
        "symlink",
        width=16,
        height=16,
        duration_in_frames=1,
        assets=[B.asset("img", "assets/link.png", kind="image")],
        layers=[B.image("picture", "img")],
    )
    with pytest.raises(AssetError, match="escapes"):
        _pixel(symlink_scene, 0, root=escape_root)

    cancelled = {"value": False}
    with SceneEvaluator(waveform_full, root=tmp_path, cancelled=lambda: cancelled["value"]) as evaluator:
        assert evaluator.frame(0).shape == (36, 64, 4)
        cancelled["value"] = True
        with pytest.raises(InterruptedError):
            evaluator.frame(0)
    with SceneEvaluator(waveform_full, root=tmp_path, cancelled=True) as evaluator:
        with pytest.raises(InterruptedError):
            evaluator.frame(0)


def test_stateful_simulations_preroll_and_checkpoints() -> None:
    scene = B.scene(
        "simulation_demo",
        width=64,
        height=36,
        fps=30,
        duration_in_frames=8,
        background="#000000",
        seed=23,
        layers=[
            B.simulation(
                "sparks",
                seed=5,
                count=12,
                gravity=2.5,
                restitution=0.7,
                radius=0.02,
                color="#FFCC00",
                colors=("#FFCC00", "#FF6688"),
                preroll=12,
            )
        ],
    )
    layer = scene.layers[0]
    fps = Fraction(30)
    with SceneEvaluator(scene) as evaluator:
        frames = [evaluator.frame(frame) for frame in range(8)]
    assert all(frame.shape == (36, 64, 4) for frame in frames)
    assert all(int(np.count_nonzero(np.max(frame[:, :, :3], axis=2) > 20)) > 10 for frame in frames)
    with SceneEvaluator(scene) as repeated:
        assert np.array_equal(repeated.frame(3), frames[3])
    assert not np.array_equal(frames[0], frames[4])

    with pytest.raises(ValidationError):
        B.simulation("invalid", preroll=None, checkpoint=None)
    no_preroll_layer = layer.model_copy(update={"preroll": None})
    no_preroll_scene = scene.model_copy(update={"layers": (no_preroll_layer,)})
    assert not np.array_equal(_render_rgb(no_preroll_scene, 0), _render_rgb(scene, 0))
    preroll_layer = layer.model_copy(update={"preroll": 4})
    state_with = resolve_simulation_state(layer, 2.0, fps, 123)
    state_without = resolve_simulation_state(preroll_layer, 2.0, fps, 123)
    assert state_with != state_without
    assert resolve_simulation_state(layer, 2.0, fps, 123) == resolve_simulation_state(
        layer, 2.0, fps, 123
    )

    checkpoint = capture_simulation_checkpoint(layer, frame=3, fps=fps, scene_seed=23)
    assert checkpoint.frame == 3
    assert checkpoint.config_digest == simulation_config_digest(layer, fps)
    assert len(checkpoint.state) == layer.count
    resumed = layer.model_copy(update={"checkpoint": checkpoint, "preroll": None})
    resumed_scene = scene.model_copy(update={"layers": (resumed,)})
    for frame in (3, 4, 7):
        assert np.array_equal(_render_rgb(scene, frame), _render_rgb(resumed_scene, frame))
    with pytest.raises(ValueError, match="stale"):
        stale = layer.model_copy(update={"gravity": 4.0, "checkpoint": checkpoint})
        resolve_simulation_state(stale, 4.0, fps, 123)
    with pytest.raises(ValueError, match="after requested frame"):
        resolve_simulation_state(resumed, 2.0, fps, 123)
    with pytest.raises(ValueError):
        capture_simulation_checkpoint(layer, frame=-1, fps=fps)
    with pytest.raises(ValueError, match="negative"):
        resolve_simulation_state(layer, -1.0, fps, 123)

    preroll_only_scene = B.scene(
        "simulation_preroll_effect",
        width=64,
        height=36,
        fps=30,
        duration_in_frames=2,
        background="#000000",
        seed=23,
        layers=[layer.model_copy(update={"checkpoint": None, "preroll": 30})],
    )
    with SceneEvaluator(preroll_only_scene) as evaluator:
        assert _center_count(evaluator.frame(0)) > 10


def _render_rgb(scene: Scene, frame: int, **kwargs) -> np.ndarray:
    with SceneEvaluator(scene, **kwargs) as evaluator:
        return evaluator.frame(frame)


def test_chart_nested_scene_and_seeded_rendering(tmp_path: Path) -> None:
    chart_scene = B.scene(
        "chart_demo",
        width=96,
        height=54,
        duration_in_frames=11,
        background="#101820",
        props={
            "rows": B.prop(
                "array",
                default=[
                    {"label": "A", "value": 3},
                    {"label": "B", "value": 8},
                    {"label": "C", "value": 5},
                ],
            )
        },
        layers=[
            B.chart(
                "bars",
                chart="bar",
                box=B.box(0.05, 0.2, 0.9, 0.7),
                data=[
                    B.chart_point("One", 2, "#FF8800"),
                    B.chart_point("Two", 9, "#00CCFF"),
                    B.chart_point("Three", 5),
                ],
                title="Scores",
                progress=B.track([(0, 0.0), (10, 1.0)]),
                show_values=True,
                background="#00000000",
            )
        ],
    )
    with SceneEvaluator(chart_scene) as evaluator:
        early = evaluator.frame(1)
        late = evaluator.frame(10)
    bg = np.array([16, 24, 32], dtype=np.uint8)
    early_visible = int(np.count_nonzero(np.any(early[:, :, :3] != bg, axis=2)))
    late_visible = int(np.count_nonzero(np.any(late[:, :, :3] != bg, axis=2)))
    assert late_visible > early_visible > 10
    assert not np.array_equal(early, late)
    prop_chart = B.scene(
        "prop_chart",
        width=96,
        height=54,
        duration_in_frames=2,
        background="#101820",
        props={
            "rows": B.prop(
                "array",
                default=[
                    {"label": "A", "value": 3, "color": "#FF8800"},
                    {"label": "B", "value": 8},
                ],
            )
        },
        layers=[
            B.chart(
                "bars",
                chart="bar",
                data_from_prop="rows",
                box=B.box(0.05, 0.2, 0.9, 0.7),
            )
        ],
    )
    with SceneEvaluator(prop_chart) as evaluator:
        first = evaluator.frame(0)
    with SceneEvaluator(
        prop_chart,
        props={"rows": [{"label": "A", "value": 9}, {"label": "B", "value": 1}]},
    ) as evaluator:
        second = evaluator.frame(0)
    assert not np.array_equal(first, second)
    with pytest.raises(ValueError, match="must be finite"):
        _pixel(
            prop_chart,
            frame=0,
            root=tmp_path,
            props={"rows": [{"label": "A", "value": "nan"}]},
        )

    inner = B.scene(
        "inner",
        width=32,
        height=24,
        duration_in_frames=4,
        background="#223344",
        props={
            "label": B.prop("string", default="Inner"),
            "tint": B.prop("color", default="#FF8800"),
        },
        layers=[
            B.rect("fill", box=B.box(0.1, 0.1, 0.8, 0.8), fill="#FF8800"),
            B.text(
                "label",
                "{label}",
                box=B.box(0.1, 0.2, 0.8, 0.6),
                size=0.3,
                color="#FFFFFF",
                align="center",
                valign="middle",
            ),
        ],
    )
    outer = B.scene(
        "outer",
        width=96,
        height=64,
        fps=30,
        duration_in_frames=6,
        background="#000000",
        layers=[
            B.nested_scene(
                "nested",
                inner,
                box=B.box(0.25, 0.25, 0.5, 0.5),
                fit="stretch",
                props={"label": "Inside"},
                from_frame=2,
                duration_in_frames=2,
            )
        ],
    )
    assert _center_count(_render_rgb(outer, 0)) == 0
    with SceneEvaluator(outer) as evaluator:
        nested_frame = evaluator.frame(2)
        nested_frame_later = evaluator.frame(3)
    assert _center_count(nested_frame) > 30
    assert np.array_equal(nested_frame, nested_frame_later)
    with SceneEvaluator(outer) as evaluator:
        assert _center_count(evaluator.frame(4)) == 0
    assert _pixel(outer, 2, x=48, y=32)[0] > 200
    assert _pixel(outer, 4, x=48, y=32) == (0, 0, 0, 255)
    overridden = outer.model_copy(
        update={
            "layers": (
                outer.layers[0].model_copy(update={"props": {"label": "Overridden"}}),
            )
        }
    )
    assert not np.array_equal(_render_rgb(outer, 2), _render_rgb(overridden, 2))

    seeded_layers = [
        B.rect(
            "jitter",
            box=B.box(0.1, 0.1, 0.35, 0.35),
            fill="#00FF00",
            transform=B.transform(
                x=B.noise(seed=4, amplitude=0.15, frequency=0.5, offset=0.5),
                y=B.random_value(seed=9, minimum=0.2, maximum=0.8),
            ),
        )
    ]
    seeded = B.scene(
        "seeded_demo",
        width=48,
        height=32,
        fps=30,
        duration_in_frames=3,
        background="#000000",
        seed=11,
        layers=seeded_layers,
    )
    seeded_other = seeded.model_copy(update={"seed": 19})
    assert np.array_equal(_render_rgb(seeded, 1), _render_rgb(seeded, 1))
    assert not np.array_equal(_render_rgb(seeded, 0), _render_rgb(seeded, 1))
    assert not np.array_equal(_render_rgb(seeded, 1), _render_rgb(seeded_other, 1))


def _studio_scene(*, fill: str = "#3366FF", title: str = "Original") -> Scene:
    return B.scene(
        "studio_demo",
        title=title,
        folder="shots",
        width=64,
        height=36,
        fps=10,
        duration_in_frames=8,
        background="#000000",
        props={
            "label": B.prop("string", default="Hello", description="Title label"),
            "accent": B.prop("color", default="#33CC66"),
            "limit": B.prop("integer", default=2, minimum=1, maximum=4),
        },
        layers=[
            B.group(
                "grp",
                [
                    B.rect(
                        "tile",
                        box=B.box(0.1, 0.1, 0.4, 0.4),
                        fill=fill,
                    ),
                    B.text(
                        "caption_text",
                        "{label}",
                        box=B.box(0.1, 0.55, 0.8, 0.3),
                        size=0.2,
                        color="#FFFFFF",
                    ),
                ],
                from_frame=1,
                duration_in_frames=4,
            ),
            B.captions(
                "subs",
                [
                    B.caption(
                        "One",
                        start_frame=0,
                        end_frame=3,
                        color="#FFFFFF",
                    )
                ],
            ),
        ],
    )


def test_studio_browser_inspector_timeline_hot_reload_thumbnails_embed(
    tmp_path: Path,
) -> None:
    from openscissors.scene.patch import ScenePatchError

    root = tmp_path / "studio_project"
    scene_path = root / "shots" / "demo.scene.json"
    dump_scene(_studio_scene(), scene_path)
    (root / "shots" / "broken.scene.json").write_text("{ not json", encoding="utf8")
    events: list[dict] = []
    studio = SceneStudio(roots=[root], root=root)
    studio.on("reload", events.append)
    studio.on("select", events.append)
    studio.on("hot_reload", events.append)
    studio.on("props", events.append)
    studio.on("patch", events.append)
    studio.on("thumbnail", events.append)
    studio.on("error", events.append)
    studio.on("recovered", events.append)

    summaries = {item.id: item for item in studio.list_scenes()}
    assert "studio_demo" in summaries and "broken.scene" in summaries
    assert summaries["studio_demo"].folder == "shots"
    assert summaries["studio_demo"].props == ("accent", "label", "limit")
    assert summaries["studio_demo"].layer_count == 4
    assert summaries["broken.scene"].error
    browser = studio.browser()
    assert browser["folders"] == {"shots": ["studio_demo"]}
    assert browser["selected"] is None
    assert studio.safe_open_scene("broken.scene") is None
    assert studio.last_error and "invalid" in studio.last_error
    with pytest.raises(ValueError, match="invalid"):
        studio.open_scene("broken.scene")

    player = studio.open_scene("studio_demo", frame=2)
    assert studio.selected_id == "studio_demo"
    assert studio.browser()["selected"] == "studio_demo"
    assert player.frame == 2 and player.width == 64 and player.height == 36
    assert any(event["type"] == "select" for event in events)
    inspector = {item["name"]: item for item in studio.props_inspector()}
    assert inspector["label"]["type"] == "string"
    assert inspector["label"]["description"] == "Title label"
    assert inspector["label"]["value"] == "Hello"
    assert inspector["limit"]["minimum"] == 1
    assert inspector["limit"]["maximum"] == 4
    assert inspector["accent"]["default"] == "#33CC66"

    timeline = studio.timeline()
    assert timeline["scene"] == "studio_demo"
    assert timeline["fps"] == "10"
    assert timeline["duration_in_frames"] == 8
    assert timeline["playhead"] == 2
    assert timeline["cues"] == 1
    rows = {row["layer_id"]: row for row in timeline["tracks"]}
    assert rows["grp"]["from_frame"] == 1 and rows["grp"]["duration_in_frames"] == 4
    assert rows["tile"]["kind"] == "rect"
    assert rows["caption_text"]["kind"] == "text"
    assert rows["subs"]["kind"] == "captions"

    paths = studio.layer_paths()
    assert paths["tile"].startswith("layers[0].children[0]")
    assert studio.inspect(paths["tile"] + ".fill") == "#3366FF"
    assert studio.inspect("layers[0].id") == "grp"
    assert studio.inspect()["id"] == "studio_demo"

    before = player.render(2).copy()
    patched = studio.patch_properties({paths["tile"] + ".fill": "#00AA00"})
    assert patched is not player
    assert studio.inspect(paths["tile"] + ".fill") == "#00AA00"
    after = studio.player.render(2)
    assert not np.array_equal(before, after)
    assert events[-1]["type"] == "patch"
    kept_scene = studio.player.scene
    with pytest.raises(ScenePatchError):
        studio.patch_properties({paths["tile"] + ".fill": "not-a-color"})
    assert studio.player.scene is kept_scene
    assert studio.last_error is not None
    with pytest.raises(ScenePatchError):
        studio.patch_properties({"layers[0].no_such_field": 1})

    old_frame = studio.player.render(2).copy()
    studio.update_props({"label": "Updated"})
    assert studio.player.props["label"] == "Updated"
    assert not np.array_equal(old_frame, studio.player.render(2))
    assert any(event["type"] == "props" for event in events)
    kept_props = studio.player.props
    with pytest.raises(ValueError):
        studio.update_props({"limit": 99})
    assert studio.player.props == kept_props
    with pytest.raises(ValueError):
        studio.update_props({"unknown": 1})

    studio.seek(1)
    assert studio.step(2) == 3
    assert studio.player.frame == 3
    ended: list[dict] = []
    studio.player.on("ended", ended.append)
    studio.play(loop=False)
    studio.advance(10.0)
    assert ended and not studio.player.playing
    assert studio.player.frame == studio.player.duration - 1
    studio.seek(0)
    studio.play(loop=True)
    studio.advance(1.0)
    assert studio.player.playing
    studio.pause()
    assert not studio.player.playing
    studio.seek(-5)
    assert studio.player.frame == 0
    studio.resize(80, 45)
    assert studio.player.width == 80 and studio.player.height == 45
    studio.set_aspect("1:1", width=48)
    assert studio.player.width == 48 and studio.player.height == 48
    studio.set_aspect("16:9", width=64)
    assert studio.player.width == 64 and studio.player.height == 36
    with pytest.raises(ValueError):
        studio.set_aspect("wide")
    with pytest.raises(ValueError):
        studio.resize(0, 10)

    thumb = studio.thumbnail(width=32)
    assert thumb.is_file() and thumb.parent == root / ".osc" / "scene-thumbnails"
    with Image.open(thumb) as image:
        assert image.size == (32, 18)
    first_mtime = thumb.stat().st_mtime_ns
    assert studio.thumbnail(width=32) == thumb
    assert thumb.stat().st_mtime_ns == first_mtime
    other_thumb = studio.thumbnail("studio_demo", width=48, frame=3, transparent=True)
    assert other_thumb != thumb and other_thumb.is_file()
    with Image.open(other_thumb) as image:
        assert image.size == (48, 27) and image.mode == "RGBA"
    with pytest.raises(ValueError, match="positive"):
        studio.thumbnail(width=0)
    with pytest.raises(ValueError):
        studio.thumbnail("missing")

    config = studio.embed_config(controls=True, autoplay=True, loop=True)
    assert config["scene_id"] == "studio_demo"
    assert config["width"] == 64 and config["height"] == 36
    assert config["props"]["label"] == "Updated"
    assert config["autoplay"] is True and config["loop"] is True
    assert "play" in config["event_names"] and "error" in config["event_names"]
    html = studio.embed_html(container_id="player-host")
    assert 'id="player-host"' in html
    assert "OpenScissorsPlayer" in html
    assert "openscissors:play" in html or "event.type" in html
    assert studio.embed_html(container_id="no-script", include_script=False).count(
        "<script>"
    ) == 0

    reload_source = _studio_scene(fill="#FF00FF", title="Changed on disk")
    dump_scene(reload_source, scene_path)
    studio.refresh(reload_changed=True)
    assert any(event["type"] == "hot_reload" for event in events)
    assert studio.player is not None
    assert studio.player.scene.title == "Changed on disk"
    assert studio.inspect(paths["tile"] + ".fill") == "#FF00FF"
    assert studio.player.props["label"] == "Updated"
    assert studio.player.frame == 0

    scene_path.write_text("{ broken now", encoding="utf8")
    studio.refresh(reload_changed=True)
    assert studio.last_error and "invalid" in studio.last_error
    assert studio.safe_open_scene("studio_demo") is None
    recovered_scene = _studio_scene(fill="#00FFAA", title="Recovered")
    dump_scene(recovered_scene, scene_path)
    recovered = studio.recover()
    assert recovered is not None
    assert recovered.scene.title == "Recovered"
    assert studio.last_error is None
    assert any(event["type"] == "recovered" for event in events)
    studio.close()
    assert studio.player is None


def test_two_players_independent_events_error_recovery_responsive(
    tmp_path: Path,
) -> None:
    root = tmp_path / "players"
    root.mkdir()
    scene = B.scene(
        "player_demo",
        width=32,
        height=24,
        fps=10,
        duration_in_frames=4,
        background="#AA0000",
        props={
            "label": B.prop("string", default="Alpha"),
            "count": B.prop("integer", default=2, minimum=1, maximum=5),
            "out_width": B.prop("integer", default=32, minimum=16, maximum=128),
            "frames": B.prop("integer", default=4, minimum=1, maximum=8),
        },
        metadata=B.metadata(width="out_width", duration_in_frames="frames"),
        assets=[B.asset("pic", "assets/pic.png", kind="image")],
        layers=[
            B.image("photo", "pic", box=B.box(0, 0, 1, 1)),
            B.text(
                "label",
                "{label}",
                box=B.box(0.05, 0.3, 0.9, 0.4),
                size=0.3,
                color="#FFFFFF",
                align="center",
                valign="middle",
            ),
        ],
    )
    first = ScenePlayer(scene, root=root, cache=False, name="first")
    second = ScenePlayer(scene, root=root, cache=False, name="second")
    first_events: list[dict] = []
    second_events: list[dict] = []
    for event in ("play", "pause", "seek", "frame", "ended", "props", "resize", "error", "recovered", "rate", "loop"):
        first.on(event, first_events.append)
        second.on(event, second_events.append)
    assert first.width == 32 and first.height == 24
    assert first.duration == 4 and str(first.fps) == "10"
    assert first.props["label"] == "Alpha"

    assert first.seek(2) == 2
    assert first.frame == 2 and first.position == 2.0
    assert second.frame == 0 and second_events == []
    assert [event["type"] for event in first_events][-2:] == ["seek", "frame"]
    with pytest.raises(ValueError):
        first.seek(-1)
    with pytest.raises(ValueError):
        first.seek(4)
    with pytest.raises(ValueError):
        first.seek(float("nan"))
    assert first.seek(99, clamp=True) == 3
    assert first.step(-10) == 0
    with pytest.raises(ValueError):
        first.step(1.5)

    first.play()
    assert first.playing
    assert first.advance(0.2) == 2
    assert first.advance(0.5) == 3
    assert not first.playing
    assert any(event["type"] == "ended" for event in first_events)
    ended_before = sum(event["type"] == "ended" for event in first_events)
    first.seek(0)
    first.play(loop=True)
    assert first.advance(0.5) == 1 and first.playing
    assert sum(event["type"] == "ended" for event in first_events) == ended_before
    first.pause()
    assert not first.playing
    first.toggle()
    assert first.playing
    first.stop()
    assert not first.playing and first.frame == 0
    with pytest.raises(ValueError):
        first.advance(-0.1)
    with pytest.raises(ValueError):
        first.set_rate(0)
    first.set_rate(2.0)
    assert first.rate == 2.0
    first.set_loop(False)
    assert first.loop is False
    frozen_frame = first.frame
    first.pause()
    assert first.advance(1.0) == frozen_frame
    assert second_events == []

    fallback = first.render(1)
    assert fallback.shape == (24, 32, 4)
    assert not np.any(fallback)
    assert first.last_error and "Missing scene asset" in first.last_error
    assert any(event["type"] == "error" for event in first_events)
    with pytest.raises(AssetError):
        first.raw_render(1)
    assert second_events == []

    _write_png(root / "assets" / "pic.png", size=(8, 8), color=(0, 0, 255, 255))
    first.recover()
    assert first.last_error is None
    assert any(event["type"] == "recovered" for event in first_events)
    recovered = first.render(1)
    assert recovered[3, 8, 2] > 200 and recovered[3, 8, 0] < 60
    second_frame = second.render(0)
    assert second_frame.shape == (24, 32, 4)
    assert second_frame[3, 8, 2] > 200

    previous_props = first.props
    with pytest.raises(ValueError):
        first.set_props({"count": 99})
    assert first.props == previous_props
    assert first.last_error is not None
    assert any(event["type"] == "error" for event in first_events)
    first.set_props({"label": "Beta", "count": 3, "out_width": 48, "frames": 6})
    assert first.props["label"] == "Beta"
    assert first.width == 48 and first.duration == 6
    assert first.last_error is None
    first.resize(40, 30)
    assert first.render(0).shape == (30, 40, 4)
    with pytest.raises(ValueError):
        first.resize(-1, 10)
    with pytest.raises(ValueError):
        first.set_props("not-a-mapping")  # type: ignore[arg-type]

    thumb = first.thumbnail_bytes(0)
    assert thumb.startswith(b"\x89PNG\r\n\x1a\n")
    sized = first.thumbnail_bytes(frame=1, width=24)
    with Image.open(io.BytesIO(sized)) as image:
        assert image.size == (24, 12)
    html = first.embed_html(controls=False)
    assert "OpenScissorsPlayer" in html and "player_demo" in html
    config = first.embed_config(controls=False)
    assert config["controls"] is False
    assert config["props"]["label"] == "Beta"
    first.close()
    second.close()


def test_js_player_runtime_core_and_dom_stub(tmp_path: Path) -> None:
    player_js = SDK / "player.js"
    assert player_js.is_file()
    harness = tmp_path / "player_harness.js"
    player_path = json.dumps(str(player_js))
    harness.write_text(
        f"""
const assert = require("assert");
const api = require({player_path});
assert.strictEqual(typeof api.version, "string");
assert.ok(api.version.startsWith("1."));
(async () => {{
  const emitter = api.createEventEmitter();
  const seen = [];
  const off = emitter.on("x", (payload) => seen.push(payload));
  let onceCount = 0;
  emitter.once("y", () => {{ onceCount += 1; }});
  const defOff = emitter.once("z", () => {{ throw new Error("should be removed"); }});
  defOff();
  emitter.emit("x", {{ n: 1 }});
  off();
  emitter.emit("x", {{ n: 2 }});
  emitter.emit("x");  // no listeners left
  emitter.emit("y");
  emitter.emit("y");
  emitter.emit("z");
  assert.deepStrictEqual(seen, [{{ type: "x", n: 1 }}]);
  assert.strictEqual(onceCount, 1);
  emitter.clear();
  assert.throws(() => emitter.on("x", null), TypeError);

  const requests = [];
  const events = [];
  const core = api.createPlayerCore({{
    name: "core",
    width: 32,
    height: 24,
    fps: "30000/1001",
    duration_in_frames: 5,
    props: {{ label: "A" }},
    loop: false,
    validateProps(props) {{
      if (typeof props.label !== "string" || props.label.length === 0) throw new Error("bad label");
      return props;
    }},
    frameSource(request) {{
      requests.push(request);
      if (request.frame === 4) return Promise.reject(new Error("boom"));
      return Promise.resolve(new Uint8Array([request.frame, request.frame + 1, request.frame + 2, request.frame + 3]));
    }},
  }});
  for (const type of ["play","pause","seek","frame","ended","props","resize","error","recovered","rate","loop"]) {{
    core.on(type, (payload) => events.push(payload));
  }}
  let state = core.getState();
  assert.strictEqual(state.name, "core");
  assert.strictEqual(state.width, 32);
  assert.strictEqual(state.height, 24);
  assert.ok(Math.abs(state.fps - 30000 / 1001) < 1e-9);
  assert.strictEqual(state.duration, 5);
  assert.strictEqual(state.frame, 0);
  assert.strictEqual(state.props.label, "A");
  assert.strictEqual(state.error, null);
  assert.strictEqual(core.seek(2), 2);
  assert.strictEqual(core.seek(-1, {{ clamp: true }}), 0);
  assert.throws(() => core.seek(-1), RangeError);
  assert.throws(() => core.seek(5), RangeError);
  assert.strictEqual(core.step(-10), 0);
  assert.strictEqual(core.step(2), 2);
  core.play();
  assert.strictEqual(core.playing, true);
  assert.strictEqual(core.advance(0.2), 4);
  assert.strictEqual(core.playing, false);
  assert.ok(events.some((event) => event.type === "ended"));
  const endedCount = events.filter((event) => event.type === "ended").length;
  core.stop();
  assert.strictEqual(core.frame, 0);
  core.play({{ loop: true }});
  assert.strictEqual(core.advance(0.2), 1);
  assert.strictEqual(core.playing, true);
  assert.strictEqual(events.filter((event) => event.type === "ended").length, endedCount);
  core.pause();
  assert.strictEqual(core.playing, false);
  core.toggle();
  assert.strictEqual(core.playing, true);
  core.pause();
  assert.throws(() => core.setRate(0), RangeError);
  assert.throws(() => core.advance(-1), RangeError);
  assert.strictEqual(core.setRate(2), core);
  core.setLoop(false);
  assert.strictEqual(core.loop, false);
  core.resize(48, 36);
  assert.strictEqual(core.width, 48);
  assert.strictEqual(core.height, 36);
  assert.strictEqual(core.setProps({{ label: "B" }}).label, "B");
  assert.throws(() => core.setProps({{ label: "" }}), /bad label/);
  assert.strictEqual(core.props.label, "B");
  assert.ok(core.error.includes("bad label"));
  assert.throws(() => core.setProps(null), TypeError);
  core.recover();
  assert.strictEqual(core.error, null);
  assert.ok(events.some((event) => event.type === "recovered"));

  return Promise.resolve().then(async () => {{
    const rendered = await core.render(1);
    assert.strictEqual(rendered.length, 4);
    assert.strictEqual(rendered[0], 1);
    const request = requests[requests.length - 1];
    assert.strictEqual(request.frame, 1);
    assert.strictEqual(request.width, 48);
    assert.strictEqual(request.height, 36);
    assert.ok(Math.abs(request.fps - 30000 / 1001) < 1e-9);
    assert.strictEqual(request.props.label, "B");
    assert.strictEqual(request.transparent, false);
    assert.strictEqual(core.error, null);
    const failedRender = await core.render(4);
    assert.strictEqual(failedRender, null);
    assert.ok(core.error.includes("boom"));
    const recovered = await core.render(2);
    assert.strictEqual(recovered[0], 2);
    assert.strictEqual(core.error, null);
  }}).then(async () => {{
    const noSource = api.createPlayerCore({{ width: 4, height: 4, fps: 10, duration_in_frames: 2 }});
    const sourceErrors = [];
    noSource.on("error", (event) => sourceErrors.push(event.message));
    await assert.rejects(noSource.render(), /No frameSource/);
    assert.strictEqual(sourceErrors.length, 1);
    noSource.destroy();
    noSource.destroy();
    assert.throws(() => noSource.getState(), /destroyed/);
    assert.throws(() => noSource.seek(0), /destroyed/);
  }}).then(async () => {{
    const domEvents = [];
    const puts = [];
    class FakeImageData {{
      constructor(width, height) {{
        this.width = width;
        this.height = height;
        this.data = new Uint8ClampedArray(width * height * 4);
      }}
    }}
    globalThis.ImageData = FakeImageData;
    globalThis.CustomEvent = class CustomEvent {{
      constructor(type, init) {{
        this.type = type;
        this.detail = init && init.detail;
      }}
    }};
    const context = {{
      createImageData(width, height) {{ return new FakeImageData(width, height); }},
      putImageData(image, x, y) {{
        puts.push({{ width: image.width, height: image.height, x, y, first: image.data[0] }});
      }},
    }};
    const listeners = {{}};
    const canvas = {{
      width: 0,
      height: 0,
      style: {{}},
      parentNode: null,
      getContext(kind) {{ assert.strictEqual(kind, "2d"); return context; }},
    }};
    const container = {{
      children: [],
      dataset: {{}},
      addEventListener(type, handler) {{ listeners[type] = handler; }},
      dispatchEvent(event) {{ domEvents.push({{ type: event.type, detail: event.detail }}); }},
      appendChild(child) {{ child.parentNode = this; this.children.push(child); return child; }},
      removeChild(child) {{
        child.parentNode = null;
        this.children = this.children.filter((item) => item !== child);
        return child;
      }},
    }};
    const document = {{
      createElement(tag) {{ assert.strictEqual(tag, "canvas"); return canvas; }},
      getElementById(id) {{ return id === "host" ? container : null; }},
    }};
    const observed = {{}};
    const player = api.createPlayer({{
      name: "dom",
      document,
      container_id: "host",
      width: 16,
      height: 12,
      fps: 10,
      duration_in_frames: 3,
      props: {{ label: "X" }},
      controls: true,
      transparent: true,
      frameSource(request) {{
        return Promise.resolve(new Uint8Array(request.width * request.height * 4).fill(7));
      }},
      onEvent(event) {{
        observed[event.type] = (observed[event.type] || 0) + 1;
      }},
    }});
    assert.strictEqual(container.children.length, 1);
    assert.strictEqual(canvas.width, 16);
    assert.strictEqual(canvas.height, 12);
    assert.strictEqual(canvas.style.width, "100%");
    assert.strictEqual(typeof listeners.keydown, "function");

    const flush = () => new Promise((resolve) => setImmediate(resolve));
    player.play();
    await flush();
    assert.ok(puts.length >= 1);
    assert.strictEqual(puts[puts.length - 1].width, 16);
    assert.strictEqual(puts[puts.length - 1].first, 7);
    player.pause();
    player.setRate(2);
    assert.strictEqual(player.core.rate, 2);
    player.seek(1);
    await flush();
    assert.strictEqual(player.frame, 1);
    assert.ok(observed.frame >= 1);
    listeners.keydown({{ key: "ArrowRight", preventDefault() {{}} }});
    await flush();
    assert.strictEqual(player.frame, 2);
    let prevented = false;
    listeners.keydown({{ key: " ", preventDefault() {{ prevented = true; }} }});
    await flush();
    assert.strictEqual(prevented, true);
    player.pause();
    player.resize(20, 14);
    await flush();
    assert.strictEqual(canvas.width, 20);
    assert.strictEqual(canvas.height, 14);
    player.setProps({{ label: "Y" }});
    await flush();
    assert.strictEqual(player.core.props.label, "Y");
    assert.ok(observed.props >= 1);
    assert.ok(domEvents.some((event) => event.type === "openscissors:props"));
    player.stop();
    await flush();
    assert.strictEqual(player.frame, 0);
    assert.ok(domEvents.some((event) => event.type === "openscissors:seek"));
    player.destroy();
    assert.strictEqual(container.children.length, 0);
    assert.throws(() => player.core.getState(), /destroyed/);

    const headless = api.createPlayer({{
      headless: true,
      document,
      width: 4,
      height: 4,
      fps: 10,
      duration_in_frames: 2,
      frameSource: (request) => Promise.resolve(new Uint8Array([request.frame])),
    }});
    assert.strictEqual(headless.canvas, null);
    const drawn = await headless.render();
    assert.strictEqual(drawn.length, 1);
    headless.destroy();
  }}).then(() => {{
    console.log(JSON.stringify({{ ok: true }}));
  }}).catch((error) => {{
    console.error(error && error.stack ? error.stack : String(error));
    process.exit(1);
  }});
}})();
""",
        encoding="utf8",
    )
    result = subprocess.run(
        ["node", str(harness)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"ok": True}


def _decode_rgba_video(path: Path) -> np.ndarray:
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    return np.frombuffer(result.stdout, dtype=np.uint8)


def _ffprobe_streams(path: Path) -> list[dict]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)["streams"]


def _render_demo_scene(root: Path) -> Scene:
    _write_wav(root / "track.wav", seconds=0.6, freq=330.0)
    return B.scene(
        "render_demo",
        width=64,
        height=36,
        fps=10,
        duration_in_frames=6,
        background="#112233",
        assets=[B.asset("wav", "track.wav", kind="audio")],
        layers=[
            B.solid("solid_bg", color="#112233"),
            B.rect(
                "box",
                box=B.box(0.1, 0.1, 0.25, 0.25),
                fill="#00FF00",
                from_frame=1,
                duration_in_frames=4,
                transform=B.transform(x=B.track([(0, 0.45), (5, 0.9)])),
            ),
            B.captions(
                "subs",
                [B.caption("Hello", 0, 3, color="#FFFFFF")],
            ),
            B.audio(
                "music",
                "wav",
                from_frame=1,
                duration_in_frames=4,
                volume=0.8,
                fade_in_frames=1,
            ),
        ],
    )


def test_render_still_frames_overlay_audio_muxed_and_cancel(
    tmp_path: Path,
) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("FFmpeg is required for compiled render tests")
    root = tmp_path / "render_project"
    root.mkdir()
    scene = _render_demo_scene(root)

    compiled = compile_scene(
        scene,
        root=root,
        media_dir="compiled-media",
        include_visual=True,
        include_audio=True,
    )
    report = compiled.report()
    assert report["duration_frames"] == 6
    assert report["sequence"] == compiled.sequence
    compiled_sequence = compiled.project.sequence(compiled.sequence)
    assert report["cues"] == 1 and len(compiled_sequence.cues) == 1
    assert compiled_sequence.cues[0].text == "Hello"
    assert compiled_sequence.cues[0].span.start == 0
    assert compiled_sequence.cues[0].span.end == 3
    layers = {item["layer_id"]: item for item in report["layers"]}
    assert layers["solid_bg"]["baked"] is False
    assert layers["solid_bg"]["reason"] == "native record"
    assert layers["subs"]["baked"] is False
    assert "native cues" in layers["subs"]["reason"]
    assert layers["music"]["baked"] is False
    assert "native audio clip" in layers["music"]["reason"]
    assert layers["box"]["baked"] is True and "box" in compiled.baked_layers
    assert report["warnings"] == [] and compiled.warnings == ()
    sequence = compiled_sequence
    assert sequence.duration_frames == 6
    assert sequence.width == 64 and sequence.height == 36 and sequence.fps == Fraction(10)
    tracks = {track.kind: track for track in sequence.tracks}
    assert set(tracks) == {"video", "audio"}
    box_clip = next(
        clip
        for track in tracks["video"].clips
        for clip in [track]
        if clip.id == layers["box"]["clip"]
    )
    picture = box_clip.picture
    assert any(key.channel == "x" for key in picture.keys)
    assert [key.value for key in picture.keys if key.channel == "x"] == pytest.approx(
        [0.45, 0.54, 0.63, 0.72], abs=1e-6
    )
    audio_clip = tracks["audio"].clips[0]
    assert audio_clip.span.start == 1 and audio_clip.span.end == 5
    assert audio_clip.mix is not None
    assert audio_clip.mix.fade_in == 1
    assert compiled.media_files
    assert all(relative.startswith("compiled-media/") for relative in compiled.media_files)
    assert all((root / relative).is_file() for relative in compiled.media_files)
    asset_by_id = {asset.id: asset for asset in compiled.project.assets}
    assert asset_by_id[layers["box"]["asset"]].path.startswith("compiled-media/")
    assert asset_by_id[layers["music"]["asset"]].path == "track.wav"
    dumped = compiled.project.model_dump(mode="json")
    assert type(compiled.project).model_validate(json.loads(json.dumps(dumped))) == compiled.project
    second = compile_scene(
        scene,
        root=root,
        media_dir="compiled-media",
        include_visual=True,
        include_audio=True,
    )
    assert second.project.model_dump(mode="json") == dumped
    assert second.report() == report

    still_path = root / "still.png"
    progress: list[dict] = []
    still = render_still(
        scene,
        still_path,
        frame=2,
        root=root,
        progress=progress.append,
    )
    assert still.kind == "still" and still.frames == 1 and still.codec == "png"
    assert still.width == 64 and still.height == 36
    assert still.fps == Fraction(10) and still.alpha is False
    assert still.bytes == still_path.stat().st_size
    assert progress[0]["phase"] == "rendering" and progress[-1]["phase"] == "finished"
    with Image.open(still_path) as image:
        loaded = np.asarray(image.convert("RGBA"))
    direct = _render_rgb(scene, 2, root=root)
    assert np.array_equal(loaded, direct)
    with pytest.raises(FileExistsError):
        render_still(scene, still_path, frame=2, root=root)
    still_path.write_bytes(b"sentinel")
    with pytest.raises(FileExistsError):
        render_still(scene, still_path, frame=2, root=root)
    assert still_path.read_bytes() == b"sentinel"
    overwritten = render_still(scene, still_path, frame=3, root=root, overwrite=True)
    assert overwritten.bytes == still_path.stat().st_size
    with Image.open(still_path) as image:
        assert np.array_equal(np.asarray(image.convert("RGBA")), _render_rgb(scene, 3, root=root))

    alpha_path = root / "alpha.png"
    alpha_result = render_still(scene, alpha_path, frame=1, root=root, transparent=True)
    assert alpha_result.alpha is True
    with Image.open(alpha_path) as image:
        assert image.mode == "RGBA" and image.size == (64, 36)
    with pytest.raises(ValueError):
        render_still(scene, root / "missing-dir" / "x.png", root=root)
    with pytest.raises(ValueError):
        render_still(scene, root / "bad-props.png", root=root, props={"unknown": 1})
    assert not (root / "bad-props.png").exists()
    with pytest.raises(InterruptedError):
        render_still(scene, root / "cancelled.png", root=root, cancelled=True)
    assert not (root / "cancelled.png").exists()

    frames_dir = root / "frames"
    frames_progress: list[dict] = []
    frames = render_frames(
        scene,
        frames_dir,
        start=1,
        end=4,
        pattern="f_{:03d}.png",
        root=root,
        progress=frames_progress.append,
    )
    assert frames.kind == "frames" and frames.frames == 3
    assert frames.files == tuple(
        str(frames_dir / f"f_{index:03d}.png") for index in range(1, 4)
    )
    assert all(Path(item).is_file() for item in frames.files)
    assert frames_progress[-1] == {"phase": "finished", "rendered": 3, "total": 3}
    for index, frame in enumerate((1, 2, 3)):
        with Image.open(frames.files[index]) as image:
            assert np.array_equal(
                np.asarray(image.convert("RGBA")),
                _render_rgb(scene, frame, root=root),
            )
    with pytest.raises(FileExistsError):
        render_frames(scene, frames_dir, start=1, end=4, pattern="f_{:03d}.png", root=root)
    with pytest.raises(ValueError):
        render_frames(scene, root / "range", start=0, end=7, root=root)
    with pytest.raises(ValueError):
        render_frames(scene, root / "range", start=3, end=3, root=root)
    with pytest.raises(ValueError):
        render_frames(scene, root / "range", pattern="../f_{:03d}.png", root=root)

    cancel_state = {"cancel": False}

    def cancel_progress(payload: dict) -> None:
        if payload["phase"] == "rendering" and payload["rendered"] == 1:
            cancel_state["cancel"] = True

    partial_dir = root / "partial"
    with pytest.raises(InterruptedError):
        render_frames(
            scene,
            partial_dir,
            start=0,
            end=3,
            root=root,
            cancelled=lambda: cancel_state["cancel"],
            progress=cancel_progress,
        )
    assert not partial_dir.exists()

    overlay_path = root / "overlay.mkv"
    overlay = render_overlay(
        scene,
        overlay_path,
        start=1,
        end=4,
        root=root,
        codec="ffv1",
        transparent=True,
    )
    assert overlay.kind == "overlay" and overlay.frames == 3
    assert overlay.codec == "ffv1" and overlay.alpha is True
    decoded = _decode_rgba_video(overlay_path).reshape(3, 36, 64, 4)
    for offset, frame in enumerate((1, 2, 3)):
        expected = _render_rgb(scene, frame, root=root, transparent=True)
        assert np.array_equal(decoded[offset], expected)
    with pytest.raises(ValueError):
        render_overlay(scene, root / "bad.mov", root=root, codec="nope")
    with pytest.raises(InterruptedError):
        render_overlay(scene, root / "overlay-cancel.mkv", root=root, codec="ffv1", cancelled=True)
    assert not (root / "overlay-cancel.mkv").exists()
    overlay_audio = render_overlay(
        scene,
        root / "overlay-audio.mkv",
        root=root,
        codec="ffv1",
        transparent=True,
        with_audio=True,
    )
    assert overlay_audio.bytes > 0
    stream_kinds = {stream["codec_type"] for stream in _ffprobe_streams(root / "overlay-audio.mkv")}
    assert stream_kinds == {"video", "audio"}

    audio_path = root / "audio.wav"
    audio_result = render_audio(scene, audio_path, root=root)
    assert audio_result.kind == "audio" and audio_result.frames == 6
    assert audio_result.codec == "pcm_s16le" and audio_result.path == audio_path
    with wave.open(str(audio_path), "rb") as handle:
        channels = handle.getnchannels()
        rate = handle.getframerate()
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
        samples = samples.reshape(-1, channels).astype(np.float64)
    assert rate >= 8000
    assert abs(samples.shape[0] / rate - 0.6) < 0.03
    start_samples = int(rate * 0.03)
    mid_samples = slice(int(rate * 0.2), int(rate * 0.4))
    assert float(np.sqrt(np.mean(samples[:start_samples] ** 2))) < 100.0
    assert float(np.sqrt(np.mean(samples[mid_samples] ** 2))) > 200.0
    with pytest.raises(FileExistsError):
        render_audio(scene, audio_path, root=root)
    with pytest.raises(ValueError):
        render_audio(scene, root / "bad.wav", root=root, codec="bad codec")

    muxed_path = root / "muxed.mp4"
    muxed = render_video(scene, muxed_path, root=root, mux_audio=True)
    assert muxed.kind == "muxed" and muxed.frames == 6
    assert muxed.codec == "h264" and muxed.bytes == muxed_path.stat().st_size
    assert "compile" in muxed.report and "plan" in muxed.report
    assert {stream["codec_type"] for stream in _ffprobe_streams(muxed_path)} == {
        "video",
        "audio",
    }
    silent_path = root / "silent.mp4"
    silent = render_video(scene, silent_path, root=root, mux_audio=False)
    assert silent.kind == "video" and silent.frames == 6
    assert {stream["codec_type"] for stream in _ffprobe_streams(silent_path)} == {"video"}
    with pytest.raises(FileExistsError):
        render_video(scene, muxed_path, root=root)
    with pytest.raises(InterruptedError):
        render_video(scene, root / "video-cancel.mp4", root=root, cancelled=True)
    assert not (root / "video-cancel.mp4").exists()

    preview = ScenePreview(scene, root=root, cache=True)
    first = preview.frame(2)
    cache_path = preview._cache_path(2)
    assert cache_path.is_file()
    assert np.array_equal(first, preview.frame(2))
    assert np.array_equal(preview.frame(1), _render_rgb(scene, 1, root=root))
    repeated = list(preview.loop(start=0, end=2, times=2))
    assert len(repeated) == 4
    assert np.array_equal(repeated[0], repeated[2])
    preview.clear_cache()
    assert not cache_path.exists()
    preview.update_props({})
    assert preview.width == 64 and preview.height == 36
    with pytest.raises(ValueError):
        list(preview.iter_frames(start=0, end=99))
    preview.close()


def test_deploy_chunk_join_equals_continuous_and_retries_directory_queue(
    tmp_path: Path,
) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("FFmpeg is required for distributed chunk tests")
    root = tmp_path / "chunk_project"
    root.mkdir()
    scene = _render_demo_scene(root)
    widths = 64

    output = root / "chunked.mkv"
    report = render_scene_chunks(
        scene,
        output,
        root=root,
        chunk_size=2,
        workers=2,
        progress=None,
    )
    assert report["path"] == str(output.resolve())
    assert report["frames"] == 6 and report["chunks"] and len(report["chunks"]) == 3
    assert [chunk["start"] for chunk in report["chunks"]] == [0, 2, 4]
    assert [chunk["end"] for chunk in report["chunks"]] == [2, 4, 6]
    assert all(chunk["attempts"] == 1 for chunk in report["chunks"])
    assert report["adapter"] == "local" and report["bytes"] == output.stat().st_size
    decoded = _decode_rgba_video(output).reshape(6, 36, widths, 4)
    for frame in range(6):
        assert np.array_equal(decoded[frame], _render_rgb(scene, frame, root=root))
    with pytest.raises(FileExistsError):
        render_scene_chunks(scene, output, root=root)
    with pytest.raises(ValueError):
        render_scene_chunks(scene, root / "bad.mkv", root=root, chunk_size=0)
    with pytest.raises(ValueError):
        render_scene_chunks(scene, root / "bad.mkv", root=root, workers=0)
    with pytest.raises(ValueError):
        render_scene_chunks(scene, root / "bad.mkv", root=root, retries=-1)
    with pytest.raises(ValueError):
        render_scene_chunks(scene, root / "bad.mkv", root=root, start=4, end=2)

    muxed_path = root / "chunked-muxed.mp4"
    muxed = render_scene_chunks(
        scene,
        muxed_path,
        root=root,
        chunk_size=3,
        mux_audio=True,
    )
    assert muxed["frames"] == 6
    assert {stream["codec_type"] for stream in _ffprobe_streams(muxed_path)} == {
        "video",
        "audio",
    }

    canonical = canonical_scene_json(scene)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    base_job = {
        "index": 0,
        "output_name": "chunk.mkv",
        "scene": json.loads(canonical),
        "scene_digest": digest,
        "props": {},
        "root": str(root.resolve()),
        "start_frame": 0,
        "end_frame": 2,
        "codec": "ffv1",
        "pixel_format": "rgba",
    }
    work = root / "direct-chunk"
    direct_chunk = execute_chunk_job(base_job, work)
    assert direct_chunk["frames"] == 2 and direct_chunk["attempts"] == 1
    assert Path(work / "chunk.mkv").is_file()
    bad_digest = {**base_job, "scene_digest": "0" * 64}
    with pytest.raises(ValueError, match="digest"):
        execute_chunk_job(bad_digest, root / "bad-chunk")
    bad_name = {**base_job, "output_name": "../escape.mkv"}
    with pytest.raises(ValueError, match="plain filename"):
        execute_chunk_job(bad_name, root / "bad-chunk")
    bad_range = {**base_job, "start_frame": 0, "end_frame": 99}
    with pytest.raises(ValueError, match="exceeds"):
        execute_chunk_job(bad_range, root / "bad-chunk")
    bad_codec = {**base_job, "codec": "h264"}
    with pytest.raises(ValueError, match="FFV1"):
        execute_chunk_job(bad_codec, root / "bad-chunk")

    manual_root = root / "manual-queue"
    manual = DirectoryQueueAdapter(manual_root, auto_run=False)
    holder: dict = {}

    def run_manual() -> None:
        try:
            holder["report"] = render_scene_chunks(
                scene,
                root / "manual-output.mkv",
                root=root,
                chunk_size=3,
                adapter=manual,
                poll_interval=0.005,
                timeout=15,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            holder["error"] = exc

    worker = threading.Thread(target=run_manual)
    worker.start()
    drained = 0
    deadline = time.monotonic() + 15
    while worker.is_alive() and time.monotonic() < deadline:
        if list((manual_root / "queue").glob("*.json")):
            drained += manual.drain_all()
        time.sleep(0.005)
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert "error" not in holder, holder.get("error")
    assert drained == 2
    assert holder["report"]["adapter"] == "DirectoryQueueAdapter"
    manual_decoded = _decode_rgba_video(root / "manual-output.mkv").reshape(6, 36, 64, 4)
    assert np.array_equal(manual_decoded[2], _render_rgb(scene, 2, root=root))

    state_adapter = DirectoryQueueAdapter(root / "state-queue", auto_run=False)
    queued_id = state_adapter.submit({"index": 0, "output_name": "never.mkv"})
    assert state_adapter.poll(queued_id) == "queued"
    assert state_adapter.result(queued_id) is None
    with pytest.raises(FileNotFoundError):
        state_adapter.fetch(queued_id, root / "nope.mkv")
    state_adapter.cancel(queued_id)
    assert state_adapter.poll(queued_id) == "cancelled"
    state_adapter.cancel(queued_id)
    assert state_adapter.drain_once() is None
    failed_adapter = DirectoryQueueAdapter(
        root / "failed-queue",
        auto_run=True,
        runner=lambda job, work: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    failed_id = failed_adapter.submit({"index": 0, "output_name": "x.mkv"})
    assert failed_adapter.poll(failed_id) == "failed"
    failed_result = failed_adapter.result(failed_id)
    assert failed_result is not None and "boom" in failed_result["error"]
    with pytest.raises(FileNotFoundError):
        failed_adapter.fetch(failed_id, root / "failed.mkv")

    flaky_attempts: dict[int, int] = {}

    def flaky_runner(job: dict, work_dir: Path) -> dict:
        index = job["index"]
        flaky_attempts[index] = flaky_attempts.get(index, 0) + 1
        if index == 1 and flaky_attempts[index] == 1:
            raise RuntimeError("transient chunk failure")
        return execute_chunk_job(job, work_dir)

    retry_adapter = DirectoryQueueAdapter(
        root / "retry-queue", auto_run=True, runner=flaky_runner
    )
    retry_report = render_scene_chunks(
        scene,
        root / "retry-output.mkv",
        root=root,
        chunk_size=2,
        adapter=retry_adapter,
        retries=1,
        poll_interval=0.005,
    )
    assert flaky_attempts == {0: 1, 1: 2, 2: 1}
    assert [chunk["attempts"] for chunk in retry_report["chunks"]] == [1, 2, 1]
    def always_fail_runner(job: dict, work_dir: Path) -> dict:
        raise RuntimeError("transient chunk failure")

    with pytest.raises(ValueError, match="failed after 1 attempts"):
        render_scene_chunks(
            scene,
            root / "retry-fail.mkv",
            root=root,
            chunk_size=2,
            adapter=DirectoryQueueAdapter(
                root / "retry-fail-queue",
                auto_run=True,
                runner=always_fail_runner,
            ),
            poll_interval=0.005,
        )
    assert not (root / "retry-fail.mkv").exists()

    timeout_adapter = DirectoryQueueAdapter(root / "timeout-queue", auto_run=False)
    with pytest.raises(TimeoutError):
        render_scene_chunks(
            scene,
            root / "timeout.mkv",
            root=root,
            chunk_size=3,
            adapter=timeout_adapter,
            poll_interval=0.01,
            timeout=0.03,
        )
    assert not (root / "timeout.mkv").exists()
    cancel_adapter = DirectoryQueueAdapter(root / "cancel-queue", auto_run=False)
    cancel_calls = {"count": 0}

    def cancel_on_second() -> bool:
        cancel_calls["count"] += 1
        return cancel_calls["count"] > 1

    with pytest.raises(InterruptedError):
        render_scene_chunks(
            scene,
            root / "cancel-adapter.mkv",
            root=root,
            chunk_size=2,
            adapter=cancel_adapter,
            cancelled=cancel_on_second,
            poll_interval=0.005,
        )
    cancelled_states = [
        cancel_adapter.poll(path.stem)
        for path in (root / "cancel-queue" / "cancelled").glob("*.json")
    ]
    assert cancelled_states and all(state == "cancelled" for state in cancelled_states)


def test_http_cloud_queue_adapter_and_bundle(tmp_path: Path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is required for chunk output decoding")
    root = tmp_path / "http_project"
    root.mkdir()
    scene = _render_demo_scene(root)

    state: dict = {
        "jobs": {},
        "next": 0,
        "authorization": [],
        "unauthorized": 0,
        "lock": threading.Lock(),
    }
    work_root = root / "server_work"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return

        def _send(self, code: int, payload, content_type: str = "application/json") -> None:
            if isinstance(payload, bytes):
                body = payload
            else:
                body = json.dumps(payload).encode("utf8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization")
            with state["lock"]:
                state["authorization"].append(header)
            if header != "Bearer s3cret":
                with state["lock"]:
                    state["unauthorized"] += 1
                self._send(401, {"error": "unauthorized"})
                return False
            return True

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b"{}"
            if not self._authorized():
                return
            if self.path == "/jobs":
                try:
                    envelope = json.loads(body.decode("utf8"))
                    job = envelope.get("job", envelope)
                    with state["lock"]:
                        state["next"] += 1
                        job_id = f"job-{state['next']}"
                    work = work_root / job_id
                    result = execute_chunk_job(job, work)
                    output = (work / result["output_name"]).read_bytes()
                    with state["lock"]:
                        state["jobs"][job_id] = {
                            "status": "done",
                            "result": result,
                            "output": output,
                            "job": job,
                        }
                    self._send(202, {"job_id": job_id})
                except Exception as exc:
                    self._send(400, {"error": str(exc)})
                return
            if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
                job_id = self.path.split("/")[2]
                with state["lock"]:
                    if job_id not in state["jobs"]:
                        self._send(404, {"error": "missing"})
                        return
                    state["jobs"][job_id]["status"] = "cancelled"
                self._send(200, {"status": "cancelled"})
                return
            self._send(404, {"error": "not found"})

        def do_GET(self) -> None:
            if not self._authorized():
                return
            parts = self.path.strip("/").split("/")
            if len(parts) < 2 or parts[0] != "jobs":
                self._send(404, {"error": "not found"})
                return
            job_id = parts[1]
            with state["lock"]:
                record = state["jobs"].get(job_id)
                if record is None:
                    self._send(404, {"error": "missing"})
                    return
                if len(parts) == 2:
                    self._send(200, {"job_id": job_id, "status": record["status"]})
                    return
                if parts[2] == "result":
                    if record["status"] != "done":
                        self._send(404, {"error": "not ready"})
                    else:
                        self._send(200, record["result"])
                    return
                if parts[2] == "output":
                    self._send(200, record["output"], "application/octet-stream")
                    return
            self._send(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(ValueError):
            HttpQueueAdapter("ftp://example.invalid")
        with pytest.raises(ValueError):
            HttpQueueAdapter(base_url + "?token=x")
        with pytest.raises(ValueError):
            HttpQueueAdapter(base_url, timeout=0)
        wrong = HttpQueueAdapter(base_url, token="wrong-secret", timeout=5)
        with pytest.raises(HttpQueueError) as excinfo:
            wrong.submit({"index": 0})
        assert "wrong-secret" not in str(excinfo.value)
        assert state["unauthorized"] == 1

        adapter = HttpQueueAdapter(base_url, token="s3cret", timeout=10)
        with pytest.raises(ValueError):
            adapter.poll("../escape")
        with pytest.raises(ValueError):
            adapter.fetch("bad/id", root / "out.mkv")
        with pytest.raises(HttpQueueError):
            adapter.poll("job-missing")
        assert adapter.result("job-missing") is None

        output_path = root / "http-output.mkv"
        report = render_scene_chunks(
            scene,
            output_path,
            root=root,
            chunk_size=2,
            adapter=adapter,
            poll_interval=0.005,
            timeout=30,
        )
        assert report["adapter"] == "HttpQueueAdapter"
        assert report["frames"] == 6 and len(report["chunks"]) == 3
        assert all(chunk["attempts"] == 1 for chunk in report["chunks"])
        decoded = _decode_rgba_video(output_path).reshape(6, 36, 64, 4)
        for frame in range(6):
            assert np.array_equal(decoded[frame], _render_rgb(scene, frame, root=root))
        assert state["authorization"].count("Bearer s3cret") >= 7
        assert "Bearer wrong-secret" in state["authorization"]
        assert all(
            header in ("Bearer s3cret", "Bearer wrong-secret")
            for header in state["authorization"]
        )
        adapter.cancel("job-1")
        assert state["jobs"]["job-1"]["status"] == "cancelled"
        assert adapter.poll("job-1") == "cancelled"
        with pytest.raises(HttpQueueError, match="404"):
            adapter.fetch("job-missing", root / "missing.mkv")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    bundle_root = tmp_path / "bundle_project"
    bundle_root.mkdir()
    _write_png(bundle_root / "assets" / "pic.png", size=(8, 8), color=(255, 128, 0, 255))
    _write_wav(bundle_root / "assets" / "sound.wav", seconds=0.2)
    (bundle_root / "fonts").mkdir()
    (bundle_root / "fonts" / "demo.ttf").write_bytes(b"font-bytes")
    bundle_scene_def = B.scene(
        "bundle_demo",
        width=48,
        height=32,
        fps=12,
        duration_in_frames=4,
        background="#000000",
        props={"label": B.prop("string", default="Bundle")},
        assets=[
            B.asset("img", "assets/pic.png", kind="image"),
            B.asset("wav", "assets/sound.wav", kind="audio"),
        ],
        layers=[
            B.image("photo", "img"),
            B.text("title", "{label}", font_file="fonts/demo.ttf", size=0.2),
            B.audio("sound", "wav"),
        ],
    )
    (bundle_root / "dist").mkdir()
    directory_bundle = bundle_root / "dist" / "bundle"
    breakdown = bundle_scene(
        bundle_scene_def,
        directory_bundle,
        root=bundle_root,
        props={"label": "Packaged"},
    )
    assert breakdown["path"] == str(directory_bundle.resolve())
    manifest = verify_bundle(directory_bundle)
    assert manifest["scene_id"] == "bundle_demo"
    assert manifest["props"]["label"] == "Packaged"
    assert manifest["duration_in_frames"] == 4
    paths = {item["path"] for item in manifest["files"]}
    assert paths == {"assets/pic.png", "assets/sound.wav", "fonts/demo.ttf"}
    assert (directory_bundle / "scene.scene.json").is_file()
    assert (directory_bundle / "bundle.json").is_file()
    assert all(
        hashlib.sha256((directory_bundle / item["path"]).read_bytes()).hexdigest()
        == item["sha256"]
        for item in manifest["files"]
    )
    assert manifest["scene_digest"] == hashlib.sha256(
        (directory_bundle / "scene.scene.json").read_bytes()
    ).hexdigest()
    with pytest.raises(FileExistsError):
        bundle_scene(bundle_scene_def, directory_bundle, root=bundle_root)
    bundle_scene(bundle_scene_def, directory_bundle, root=bundle_root, overwrite=True)
    first_zip = bundle_root / "dist" / "one.zip"
    second_zip = bundle_root / "dist" / "two.zip"
    bundle_scene(bundle_scene_def, first_zip, root=bundle_root)
    bundle_scene(bundle_scene_def, second_zip, root=bundle_root)
    assert first_zip.read_bytes() == second_zip.read_bytes()
    with zipfile.ZipFile(first_zip) as archive:
        assert set(archive.namelist()) == {
            "scene.scene.json",
            "bundle.json",
            "assets/pic.png",
            "assets/sound.wav",
            "fonts/demo.ttf",
        }
    assert verify_bundle(first_zip)["scene_id"] == "bundle_demo"

    (directory_bundle / "assets" / "pic.png").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_bundle(directory_bundle)
    with pytest.raises(ValueError, match="scene digest mismatch"):
        (directory_bundle / "scene.scene.json").write_text(
            (directory_bundle / "scene.scene.json").read_text(encoding="utf8") + " ",
            encoding="utf8",
        )
        verify_bundle(directory_bundle)
    with pytest.raises(ValueError, match="parent directory"):
        bundle_scene(bundle_scene_def, bundle_root / "no-parent" / "bundle", root=bundle_root)

    missing_scene = bundle_scene_def.model_copy(
        update={"assets": (B.asset("img", "assets/missing.png", kind="image"),)}
    )
    with pytest.raises(ValueError, match="Missing scene asset"):
        bundle_scene(missing_scene, bundle_root / "dist" / "missing", root=bundle_root)
    bad_fp = bundle_scene_def.model_copy(
        update={
            "assets": (
                B.asset("img", "assets/pic.png", kind="image", fingerprint="0" * 64),
                B.asset("wav", "assets/sound.wav", kind="audio"),
            )
        }
    )
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        bundle_scene(bad_fp, bundle_root / "dist" / "badfp", root=bundle_root)
    outside = tmp_path / "outside.png"
    _write_png(outside, size=(4, 4))
    link = bundle_root / "assets" / "linked.png"
    if not link.exists():
        link.symlink_to(outside)
    escaping = bundle_scene_def.model_copy(
        update={
            "assets": (
                B.asset("img", "assets/linked.png", kind="image"),
                B.asset("wav", "assets/sound.wav", kind="audio"),
            )
        }
    )
    with pytest.raises(ValueError, match="escapes"):
        bundle_scene(escaping, bundle_root / "dist" / "escape", root=bundle_root)
    with pytest.raises(FileNotFoundError):
        verify_bundle(bundle_root / "dist" / "nope.zip")
