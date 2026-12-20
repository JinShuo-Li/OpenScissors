"""Native workflow fixtures, timing, assets, audio and TSX evaluation parity."""

from __future__ import annotations

import math
import os
import shutil
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from test_motion_parity import (
    chapter_card_scene,
    lower_third_scene,
    nested_workflow_scene,
    title_workflow_scene,
)

from openscissors.scene import builders as B
from openscissors.scene.anim import evaluate_number, evaluate_picture, evaluate_transform
from openscissors.scene.compile import compile_scene
from openscissors.scene.evaluate import SceneEvaluator
from openscissors.scene.media import AssetError
from openscissors.scene.remotion_translate import translate_tsx
from openscissors.scene.render import render_audio, render_frames, render_still
from openscissors.scene.schema import validate_scene


def _write_badge(root: Path, color: tuple[int, int, int, int] = (40, 220, 90, 255)) -> Path:
    target = root / "media" / "badge.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (32, 32), color).save(target)
    return target


def _green_pixels(array: np.ndarray) -> int:
    return int(
        np.count_nonzero((array[:, :, 1] > 150) & (array[:, :, 0] < 120))
    )


def _find_cjk_font() -> Path | None:
    override = os.environ.get("OPENSCISSORS_TEST_CJK_FONT")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.append(Path.home() / ".local/share/fonts/NotoSansSC-Regular.otf")
    candidates.extend(
        Path("/usr/share/fonts").rglob("NotoSansSC-Regular.otf")
        if Path("/usr/share/fonts").exists()
        else []
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _install_cjk_font(root: Path) -> bool:
    source = _find_cjk_font()
    if source is None:
        return False
    target = root / "fonts" / "NotoSansSC-Regular.otf"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, target)
    return True


def test_title_workflow_frame_origins_spring_timing_and_alpha_edges(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _write_badge(root)
    scene = title_workflow_scene()

    seek_order = [35, 0, 4, 31, 3, 32, 10, 6]
    with SceneEvaluator(scene, root=root) as evaluator:
        first = {frame: evaluator.frame(frame) for frame in seek_order}
    assert all(frame.shape == (360, 640, 4) for frame in first.values())
    with SceneEvaluator(scene, root=root) as fresh:
        for frame in [4, 10, 0, 32, 31, 3]:
            assert np.array_equal(fresh.frame(frame), first[frame])

    badge = (slice(21, 65), slice(281, 359))
    assert _green_pixels(first[3][badge]) == 0
    assert _green_pixels(first[4][badge]) > 500
    assert _green_pixels(first[31][badge]) > 500
    assert _green_pixels(first[32][badge]) == 0

    transform = scene.layers[3].transform
    assert evaluate_number(transform.y, 0, Fraction(30)) == pytest.approx(0.42)
    assert evaluate_number(transform.y, 10, Fraction(30)) == pytest.approx(0.34)
    # The spring overshoots its target before settling.
    assert evaluate_number(transform.y, 3, Fraction(30)) < 0.34
    assert evaluate_number(transform.y, 5, Fraction(30)) < evaluate_number(
        transform.y, 10, Fraction(30)
    )
    assert evaluate_number(transform.y, 5, Fraction(30)) != pytest.approx(0.38)
    assert evaluate_number(transform.scale, 0, Fraction(30)) == pytest.approx(0.9)
    assert evaluate_number(transform.scale, 10, Fraction(30)) == pytest.approx(1.0)
    assert evaluate_number(transform.rotation, 0, Fraction(30)) == pytest.approx(-2.0)
    assert evaluate_number(transform.rotation, 18, Fraction(30)) == pytest.approx(0.0)
    assert evaluate_number(transform.opacity, 0, Fraction(30)) == 0.0
    assert evaluate_number(transform.opacity, 3, Fraction(30)) == pytest.approx(0.5)
    assert evaluate_number(transform.opacity, 6, Fraction(30)) == 1.0

    settled = evaluate_picture(transform, None, "normal", 18, Fraction(30))
    assert (settled.x, settled.y) == pytest.approx((0.5, 0.5))
    moving = evaluate_picture(transform, None, "normal", 0, Fraction(30))
    values = evaluate_transform(transform, 0, Fraction(30))
    angle = math.radians(values.rotation)
    m00 = values.scale * math.cos(angle)
    m01 = values.scale * math.sin(angle)
    dx = 0.5 - values.anchor_x
    dy = 0.5 - values.anchor_y
    assert moving.x == pytest.approx(values.x + m00 * dx + m01 * dy)
    assert moving.y == pytest.approx(values.y - m01 * dx + m00 * dy)

    # Remove the opaque background layer to inspect mask feathering alpha.
    layered = scene.model_copy(update={"layers": scene.layers[1:]})
    with SceneEvaluator(layered, root=root) as evaluator:
        transparent = evaluator.frame(10, transparent=True)
    alpha = transparent[:, :, 3]
    assert alpha[0, 0] == 0
    assert alpha[180, 128] == 204
    assert int(((alpha > 0) & (alpha < 255)).sum()) > 1000
    row = alpha[180]
    assert np.any((row[40:80] > 0) & (row[40:80] < 204))

    with SceneEvaluator(scene, root=root) as evaluator:
        for invalid in (-1, 36):
            with pytest.raises(ValueError):
                evaluator.frame(invalid)


def test_chapter_card_sequence_timing_and_nested_scene_offsets(
    tmp_path: Path,
) -> None:
    chapter = chapter_card_scene()
    with SceneEvaluator(chapter) as evaluator:
        frames = {
            frame: evaluator.frame(frame) for frame in [37, 0, 2, 38, 10, 1]
        }
    title_box = (slice(int(0.38 * 360), int(0.58 * 360)), slice(192, 525))
    kicker_box = (slice(int(0.3 * 360), int(0.38 * 360)), slice(192, 525))
    bright = lambda region: int(  # noqa: E731
        np.count_nonzero(region[:, :, :3].max(axis=2) > 120)
    )
    assert bright(frames[0][title_box]) == 0
    assert bright(frames[1][title_box]) == 0
    assert bright(frames[2][title_box]) > 1000
    assert bright(frames[37][title_box]) > 1000
    assert bright(frames[38][title_box]) == 0
    assert bright(frames[2][kicker_box]) > 100
    assert bright(frames[37][kicker_box]) > 100
    assert bright(frames[38][kicker_box]) == 0

    sequence = chapter.layers[2]
    assert sequence.from_frame == 2 and sequence.duration_in_frames == 36
    assert sequence.trim_start == 4
    opacity = sequence.children[0].transform.opacity
    assert evaluate_number(opacity, 0, Fraction(24)) == 0.0
    assert 0.7 < evaluate_number(opacity, 4, Fraction(24)) < 1.0
    assert evaluate_number(opacity, 8, Fraction(24)) == 1.0

    nested = nested_workflow_scene()
    assert nested.layers[2].from_frame == 6
    assert nested.layers[2].duration_in_frames == 36
    assert nested.layers[2].trim_start == 2
    with SceneEvaluator(nested) as evaluator:
        ordered = {
            frame: evaluator.frame(frame) for frame in [41, 0, 6, 42, 20, 5, 8, 59]
        }
        assert evaluator.warnings == []
    outer_background = ordered[5][180, 320].tolist()
    assert ordered[0][180, 320].tolist() == outer_background
    assert ordered[5][180, 320].tolist() == outer_background
    assert ordered[6][180, 320].tolist() != outer_background
    assert not np.array_equal(ordered[6], ordered[8])
    assert ordered[42][180, 320].tolist() == outer_background
    assert ordered[59][180, 320].tolist() == outer_background
    with SceneEvaluator(nested) as fresh:
        for frame in [8, 20, 0, 42, 6]:
            assert np.array_equal(fresh.frame(frame), ordered[frame])

    overridden_layer = nested.layers[2].model_copy(
        update={"props": {"label": "Different label"}}
    )
    overridden = nested.model_copy(
        update={"layers": (*nested.layers[:2], overridden_layer)}
    )
    with SceneEvaluator(overridden) as alt:
        assert not np.array_equal(alt.frame(20), ordered[20])

    inner = B.scene(
        "clock_inner",
        width=64,
        height=36,
        fps=24,
        duration_in_frames=24,
        background="#000000",
        layers=[
            B.solid(
                "flash",
                color=B.color_track([(0, "#000000", "linear"), (24, "#FFFFFF", "linear")]),
            )
        ],
    )
    clock = B.scene(
        "clock_outer",
        width=64,
        height=36,
        fps=30,
        duration_in_frames=12,
        background="#000000",
        layers=[
            B.nested_scene(
                "callout",
                inner,
                box=B.box(0.0, 0.0, 1.0, 1.0),
                from_frame=3,
                duration_in_frames=6,
                trim_start=2,
            )
        ],
    )
    def black_frame() -> np.ndarray:
        frame = np.zeros((36, 64, 4), dtype=np.uint8)
        frame[:, :, 3] = 255
        return frame

    with SceneEvaluator(clock) as outer_evaluator, SceneEvaluator(inner) as inner_evaluator:
        assert np.array_equal(outer_evaluator.frame(2), black_frame())
        # Outer frame 3 -> content 2 -> inner 24 fps clock at 1.6.
        assert np.array_equal(outer_evaluator.frame(3), inner_evaluator.frame(1.6))
        assert np.array_equal(outer_evaluator.frame(8), inner_evaluator.frame(5.6))
        with pytest.raises(ValueError):
            inner_evaluator.frame(24)
        assert np.array_equal(outer_evaluator.frame(9), black_frame())


def test_lower_third_anchor_slide_alpha_edges_and_cjk_font(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    if not _install_cjk_font(root):
        pytest.skip("Noto Sans SC Regular font is not installed for CJK layout tests")
    scene = lower_third_scene()
    with SceneEvaluator(scene, root=root) as evaluator:
        frames = {frame: evaluator.frame(frame) for frame in [20, 0, 10, 4]}

    assert frames[20][0, 0].tolist() == [0, 0, 0, 0]
    alpha = frames[20][:, :, 3]
    assert int(alpha.max()) == 255
    assert int(((alpha > 0) & (alpha < 255)).sum()) > 1000
    assert frames[20][288, 294].tolist()[3] > 200
    assert frames[0][288, 294].tolist()[3] == 0
    row_alpha = alpha[288]
    assert int(((row_alpha[280:320] > 0) & (row_alpha[280:320] < 200)).sum()) > 0

    slide = scene.layers[0].transform.x
    assert evaluate_number(slide, 0, Fraction(30)) == pytest.approx(0.02)
    assert evaluate_number(slide, 10, Fraction(30)) == pytest.approx(0.06)
    assert evaluate_number(slide, 20, Fraction(30)) == pytest.approx(0.06)
    assert max(
        evaluate_number(slide, frame, Fraction(30)) for frame in range(0, 31)
    ) <= 0.06 + 1e-9

    name_region = frames[20][int(0.735 * 360) : int(0.81 * 360), int(0.1 * 640) : int(0.42 * 640)]
    role_region = frames[20][int(0.805 * 360) : int(0.855 * 360), int(0.1 * 640) : int(0.42 * 640)]
    assert int(np.count_nonzero(name_region[:, :, :3].max(axis=2) > 180)) > 100
    assert int(np.count_nonzero(role_region[:, :, :3].max(axis=2) > 150)) > 100

    empty_root = tmp_path / "no_fonts"
    empty_root.mkdir()
    with SceneEvaluator(scene, root=empty_root) as evaluator:
        with pytest.raises((AssetError, ValueError)):
            evaluator.frame(20)

    source = """\
import React from 'react';
import { AbsoluteFill } from 'remotion';
export const CJK = () => (
 <AbsoluteFill style={{backgroundColor:'#0B1220'}}>
  <div fontFile="fonts/NotoSansSC-Regular.otf" style={{position:'absolute',left:'10%',top:'20%',width:'80%',height:'30%',color:'#F8FAFC',fontSize:'28px',fontFamily:'Noto Sans SC',fontWeight:400,textAlign:'left'}}>林薇</div>
 </AbsoluteFill>
);
"""
    result = translate_tsx(
        source,
        composition="CJK",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=10,
    )
    assert result["status"] == "translated"
    translated = validate_scene(result["native_scene"])
    manual = B.scene(
        "manual_CJK",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=10,
        background="#0B1220",
        layers=[
            B.text(
                "label",
                "林薇",
                box=B.box(0.1, 0.2, 0.8, 0.3),
                font_family="Noto Sans SC",
                font_file="fonts/NotoSansSC-Regular.otf",
                size=28 / 360,
                weight=400,
                color="#F8FAFC",
                align="left",
                valign="top",
            )
        ],
    )
    with SceneEvaluator(translated, root=root) as left, SceneEvaluator(manual, root=root) as right:
        assert np.array_equal(left.frame(0), right.frame(0))


def test_workflow_assets_errors_and_cancellation(tmp_path: Path) -> None:
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    scene = title_workflow_scene()
    with SceneEvaluator(scene, root=empty_root) as evaluator:
        with pytest.raises(AssetError, match="Missing scene asset"):
            evaluator.frame(10)

    corrupt_root = tmp_path / "corrupt"
    corrupt_root.mkdir()
    bad_badge = corrupt_root / "media" / "badge.png"
    bad_badge.parent.mkdir(parents=True)
    bad_badge.write_bytes(b"not an image")
    with SceneEvaluator(scene, root=corrupt_root) as evaluator:
        with pytest.raises(AssetError):
            evaluator.frame(10)

    root = tmp_path / "project"
    root.mkdir()
    _write_badge(root)
    small = scene.model_copy(update={"width": 320, "height": 180})
    cancelled = {"value": False}
    with SceneEvaluator(small, root=root, cancelled=lambda: cancelled["value"]) as evaluator:
        assert evaluator.frame(4).shape == (180, 320, 4)
        cancelled["value"] = True
        with pytest.raises(InterruptedError):
            evaluator.frame(4)
    with SceneEvaluator(small, root=root, cancelled=True) as evaluator:
        with pytest.raises(InterruptedError):
            evaluator.frame(4)

    still = root / "cancelled-still.png"
    with pytest.raises(InterruptedError):
        render_still(small, still, frame=4, root=root, cancelled=True)
    assert not still.exists()

    state = {"cancel": False}

    def progress(payload: dict) -> None:
        if payload["phase"] == "rendering" and payload.get("rendered") == 1:
            state["cancel"] = True

    partial = root / "partial-frames"
    with pytest.raises(InterruptedError):
        render_frames(
            small,
            partial,
            start=0,
            end=3,
            root=root,
            cancelled=lambda: state["cancel"],
            progress=progress,
        )
    assert not partial.exists()

    delivered = root / "ok-still.png"
    result = render_still(small, delivered, frame=4, root=root)
    assert result.kind == "still" and result.frames == 1
    with Image.open(delivered) as image:
        rendered = np.asarray(image.convert("RGBA"))
    with SceneEvaluator(small, root=root) as evaluator:
        assert np.array_equal(rendered, evaluator.frame(4))


def test_audio_sync_with_source_start_trim_and_frame_origin(tmp_path: Path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is required for compiled audio rendering")
    root = tmp_path / "project"
    root.mkdir()
    rate = 48000
    samples = np.zeros(rate, dtype=np.int16)
    samples[24000] = 30000
    with wave.open(str(root / "beat.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    scene = B.scene(
        "audio_sync",
        width=64,
        height=36,
        fps=30,
        duration_in_frames=12,
        background="#000000",
        assets=[B.asset("beat", "beat.wav", kind="audio")],
        layers=[
            B.audio(
                "track",
                "beat",
                source_start=Fraction(1, 3),
                volume=1.0,
                from_frame=2,
                duration_in_frames=6,
                trim_start=1,
            )
        ],
    )
    compiled = compile_scene(
        scene, root=root, include_visual=False, include_audio=True
    )
    sequence = compiled.project.sequence(compiled.sequence)
    audio_track = next(track for track in sequence.tracks if track.kind == "audio")
    clip = audio_track.clips[0]
    assert clip.span.start == 2 and clip.span.end == 8
    assert clip.source_in == Fraction(11, 30)

    result = render_audio(scene, root / "sync.wav", root=root)
    assert result.kind == "audio" and result.frames == 12
    with wave.open(str(root / "sync.wav"), "rb") as handle:
        assert handle.getnchannels() == 2
        assert handle.getframerate() == rate
        assert handle.getnframes() == 19200
        raw = handle.readframes(handle.getnframes())
    interleaved = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
    peaks = np.where(np.max(np.abs(interleaved), axis=1) > 5000)[0]
    assert len(peaks) >= 1
    assert abs(int(peaks[0]) - 9600) <= 2
    assert not np.any(np.abs(interleaved[:9500]) > 5000)


WORKFLOW_TSX = """\
import React from 'react';
import {
  AbsoluteFill,
  Easing,
  Img,
  Sequence,
  interpolate,
  interpolateColors,
  spring,
  staticFile,
  useCurrentFrame,
} from 'remotion';

export const Workflow = () => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill style={{backgroundColor: '#0B1220'}}>
      <div
        style={{
          position: 'absolute',
          left: '10%',
          top: '20%',
          width: '40%',
          height: '30%',
          backgroundColor: interpolateColors(frame, [0, 8], ['#112233', '#334455']),
          borderRadius: '5%',
          transform: `translateX(${interpolate(frame, [0, 10], [0, 40], {easing: Easing.out(Easing.cubic), extrapolateLeft: 'clamp', extrapolateRight: 'clamp'})}px) scale(${interpolate(frame, [0, 10], [0.9, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'})})`,
          transformOrigin: 'left center',
        }}
      />
      <Sequence from={4} durationInFrames={12} trimBefore={2}>
        <div
          style={{
            position: 'absolute',
            left: '55%',
            top: '25%',
            width: '30%',
            height: '30%',
            backgroundColor: '#F59E0B',
            transform: `translate(${spring({frame: frame + 2, fps: 30, config: {damping: 16, stiffness: 140, mass: 1}}) * 20}px, 0px) rotate(3deg)`,
            transformOrigin: 'center center',
          }}
        />
      </Sequence>
      <Img
        src={staticFile('media/badge.png')}
        style={{position: 'absolute', left: '60%', top: '60%', width: '20%', height: '20%', objectFit: 'contain', opacity: 0.9}}
      />
      <div
        style={{
          position: 'absolute',
          left: '10%',
          top: '60%',
          width: '80%',
          height: '16%',
          color: '#FFFFFF',
          fontSize: '24px',
          fontFamily: 'DejaVu Sans',
          fontWeight: 700,
          textAlign: 'center',
        }}
      >
        Motion demo
      </div>
    </AbsoluteFill>
  );
};
"""


def test_translated_tsx_render_matches_native_evaluation(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _write_badge(root)
    result = translate_tsx(
        WORKFLOW_TSX,
        composition="Workflow",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=30,
    )
    assert result["status"] == "translated"
    assert result["execution_mode"] == "native"
    assert result["runtime_required"] is False
    assert result["unsupported"] == []
    assert result["translation_boundaries"] == {
        "execution_mode": "native",
        "runtime_required": False,
        "whole_composition_runtime_required": False,
        "unsupported": [],
        "live_subtrees": [],
    }
    translated = validate_scene(result["native_scene"])

    manual = B.scene(
        "manual_Workflow",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=30,
        background="#0B1220",
        assets=[B.asset("asset_0", "media/badge.png", kind="image")],
        layers=[
            B.rect(
                "card",
                box=B.box(0.1, 0.2, 0.4, 0.3),
                radius=0.05,
                fill=B.color_track(
                    [(0, "#112233", "linear"), (8, "#334455", "linear")]
                ),
                transform=B.transform(
                    x=B.track([(0, 0.1, "out"), (10, 0.1625, "linear")]),
                    y=0.35,
                    scale=B.track([(0, 0.9, "linear"), (10, 1.0, "linear")]),
                    anchor_x=0.1,
                    anchor_y=0.35,
                ),
            ),
            B.sequence(
                "reveal",
                [
                    B.rect(
                        "amber",
                        box=B.box(0.55, 0.25, 0.3, 0.3),
                        fill="#F59E0B",
                        transform=B.transform(
                            x=B.track(
                                [
                                    (
                                        -2,
                                        0.7,
                                        B.spring(
                                            stiffness=140,
                                            damping=16,
                                            mass=1,
                                            seconds=35 / 30,
                                            clamp=False,
                                        ),
                                    ),
                                    (33, 0.73125, "linear"),
                                ]
                            ),
                            y=0.4,
                            rotation=-3,
                            anchor_x=0.7,
                            anchor_y=0.4,
                        ),
                    )
                ],
                from_frame=4,
                duration_in_frames=12,
                trim_start=2,
            ),
            B.image(
                "img",
                "asset_0",
                box=B.box(0.6, 0.6, 0.2, 0.2),
                fit="contain",
                transform=B.transform(opacity=0.9),
            ),
            B.text(
                "label",
                "Motion demo",
                box=B.box(0.1, 0.6, 0.8, 0.16),
                font_family="DejaVu Sans",
                size=24 / 360,
                weight=700,
                color="#FFFFFF",
                align="center",
            ),
        ],
    )
    with SceneEvaluator(translated, root=root) as left, SceneEvaluator(manual, root=root) as right:
        for frame in [0, 2, 4, 5, 8, 10, 12, 15, 20, 29]:
            assert np.array_equal(left.frame(frame), right.frame(frame)), frame


def test_tsx_translation_boundaries_and_media_timing() -> None:
    dynamic = """\
import React from 'react';
import { AbsoluteFill, Sequence } from 'remotion';
export const Dynamic = () => (
 <AbsoluteFill style={{backgroundColor:'#000000'}}>
  <Sequence from={2}>{renderThing()}</Sequence>
  <div style={{position:'absolute',left:'10%',top:'10%',width:'20%',height:'20%',backgroundColor:'#FF0000'}} />
 </AbsoluteFill>
);
"""
    partial = translate_tsx(
        dynamic,
        composition="Dynamic",
        width=320,
        height=180,
        fps=30,
        duration_in_frames=10,
    )
    assert partial["status"] == "partial"
    assert partial["execution_mode"] == "native_with_live_subtrees"
    assert partial["runtime_required"] is True
    assert partial["whole_composition_runtime_required"] is False
    entry = partial["unsupported"][0]
    assert entry["tag"] == "expression"
    assert entry["path"] == "root/Sequence[0]/expression[0]"
    assert entry["reason"] == "dynamic child expression requires runtime evaluation"
    assert entry["separable"] is True
    assert partial["translation_boundaries"]["execution_mode"] == "native_with_live_subtrees"
    assert partial["translation_boundaries"]["runtime_required"] is True
    assert partial["translation_boundaries"]["unsupported"] == [entry]
    assert partial["translation_boundaries"]["live_subtrees"] == [
        {
            "path": "root/Sequence[0]/expression[0]",
            "execution_mode": "managed",
            "fallback": "frozen",
        }
    ]
    assert partial["native_scene"] is not None
    validate_scene(partial["native_scene"])

    group_opacity = """\
import React from 'react';
import { AbsoluteFill } from 'remotion';
export const Grouped = () => (
 <AbsoluteFill style={{backgroundColor:'#000000'}}>
  <div style={{position:'absolute',left:'10%',top:'10%',width:'80%',height:'80%',opacity:0.5}}>
    <div style={{position:'absolute',left:0,top:0,width:'20%',height:'20%',backgroundColor:'#FF0000'}} />
  </div>
 </AbsoluteFill>
);
"""
    grouped = translate_tsx(
        group_opacity,
        composition="Grouped",
        width=320,
        height=180,
        fps=30,
        duration_in_frames=10,
    )
    assert grouped["status"] == "runtime_required"
    assert grouped["native_scene"] is None
    assert grouped["whole_composition_runtime_required"] is True
    assert "DOM grouping" in grouped["unsupported"][0]["reason"]
    assert grouped["translation_boundaries"]["runtime_required"] is True
    assert grouped["frozen_plan"]["required"] is True

    overdamped = """\
import React from 'react';
import { AbsoluteFill, spring, useCurrentFrame } from 'remotion';
export const Over = () => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill style={{backgroundColor:'#000000'}}>
      <div style={{position:'absolute',left:'10%',top:'10%',width:'20%',height:'20%',backgroundColor:'#FF0000',transform:`translateX(${spring({frame, fps:30, config:{damping:100,stiffness:10,mass:1}})}px)`}} />
    </AbsoluteFill>
  );
};
"""
    over = translate_tsx(overdamped, composition="Over", width=320, height=180)
    assert over["status"] == "runtime_required"
    assert "overdamped spring" in over["unsupported"][0]["reason"]
    assert over["native_scene"] is None

    media = """\
import React from 'react';
import { AbsoluteFill, Audio, Video, staticFile } from 'remotion';
export const Media = () => (
 <AbsoluteFill style={{backgroundColor:'#000000'}}>
  <Audio src={staticFile('media/beat.wav')} trimBefore={30} trimAfter={60} volume={0.5} />
  <Video
    src={staticFile('media/clip.mp4')}
    startFrom={10}
    durationInFrames={20}
    muted
    style={{position:'absolute',left:'10%',top:'10%',width:'80%',height:'80%',objectFit:'cover'}}
  />
 </AbsoluteFill>
);
"""
    translated = translate_tsx(
        media,
        composition="Media",
        width=320,
        height=180,
        fps=30,
        duration_in_frames=60,
    )
    assert translated["status"] == "translated"
    media_scene = validate_scene(translated["native_scene"])

    def walk(layers):
        for layer in layers:
            yield layer
            yield from walk(getattr(layer, "children", ()))

    all_layers = list(walk(media_scene.layers))
    video = next(layer for layer in all_layers if layer.kind == "video")
    audio = next(layer for layer in all_layers if layer.kind == "audio")
    assert audio.source_start == Fraction(1) and audio.duration_in_frames == 30
    assert audio.volume == 0.5
    assert video.source_start == Fraction(1, 3)
    assert video.duration_in_frames == 20
    assert video.play_audio is False and video.loop is False and video.fit == "cover"

    for source, phrase in [
        (
            """import React from 'react';\nimport {AbsoluteFill, Audio, staticFile} from 'remotion';\nexport const A = () => (<AbsoluteFill><Audio src={staticFile('a.wav')} loop /></AbsoluteFill>);""",
            "Audio loop requires runtime",
        ),
        (
            """import React from 'react';\nimport {AbsoluteFill, Sequence} from 'remotion';\nexport const A = () => (<AbsoluteFill><Sequence from={0} playbackRate={2}><div style={{position:'absolute',left:0,top:0,width:'10%',height:'10%',backgroundColor:'#FFFFFF'}} /></Sequence></AbsoluteFill>);""",
            "playbackRate",
        ),
        (
            """import React from 'react';\nimport {AbsoluteFill, Img, staticFile} from 'remotion';\nexport const A = () => (<AbsoluteFill><Img src={staticFile('a.png')} trimBefore={2} /></AbsoluteFill>);""",
            "Img does not accept media trim props",
        ),
        (
            """import React from 'react';\nimport {AbsoluteFill, Video, staticFile} from 'remotion';\nexport const A = () => (<AbsoluteFill><Video src={staticFile('a.mp4')} loop trimBefore={2} /></AbsoluteFill>);""",
            "looped media with a trimmed range",
        ),
    ]:
        rejected = translate_tsx(source, composition="A", width=320, height=180)
        assert rejected["status"] == "runtime_required"
        assert any(phrase in item["reason"] for item in rejected["unsupported"])
        assert rejected["native_scene"] is None
