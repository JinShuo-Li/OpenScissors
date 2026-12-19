import json
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest

from openscissors import Project, Sequence
from openscissors.cli import main
from openscissors.composite import layer
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.effects import Key, Mask, Picture
from openscissors.media import probe
from openscissors.store import Store
from openscissors.tracking import track_region

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)


def _write_video(path: Path, frames: list[np.ndarray], fps: int = 10) -> None:
    height, width = frames[0].shape[:2]
    process = subprocess.Popen(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-c:v",
            "ffv1",
            str(path),
        ],
        stdin=subprocess.PIPE,
    )
    for frame in frames:
        process.stdin.write(np.ascontiguousarray(frame).tobytes())
    process.stdin.close()
    assert process.wait() == 0


def _project(tmp_path: Path, name: str, frames: list[np.ndarray]):
    path = tmp_path / f"{name}.mkv"
    _write_video(path, frames)
    return apply(
        Project(sequences=[Sequence(id="main", fps=10)]),
        Register(asset=probe(name, path)),
        AddTrack(track="v", kind="video"),
        Place(
            track="v",
            clip=dict(
                id="c",
                asset=name,
                span=dict(start=0, end=len(frames)),
            ),
        ),
    )


def _tracked_clip(project, result):
    return (
        apply(project, *result["operations"])
        .sequence("main")
        .tracks[0]
        .clips[0]
    )


def _channel(clip, channel):
    return [k.value for k in clip.picture.keys if k.channel == channel]


def _frames(clip, channel="mask_x"):
    return [k.frame for k in clip.picture.keys if k.channel == channel]


def _foreground_texture(seed: int, size: int = 40) -> np.ndarray:
    rng = np.random.default_rng(seed)
    texture = np.zeros((size, size, 3), np.uint8)
    blocks = 8
    ones = np.ones((size // blocks, size // blocks), int)
    texture[..., 0] = np.kron(rng.integers(120, 256, (blocks, blocks)), ones)
    texture[..., 1] = np.kron(rng.integers(0, 80, (blocks, blocks)), ones)
    texture[..., 2] = np.kron(rng.integers(0, 80, (blocks, blocks)), ones)
    return texture


def test_center_and_histogram_weighting_avoid_background_drift(tmp_path):
    height, width = 120, 200
    rng = np.random.default_rng(3)
    background = cv2.resize(
        rng.integers(30, 235, (30, 50)).astype(np.uint8),
        (width, height),
        interpolation=cv2.INTER_NEAREST,
    )
    background = np.stack([background] * 3, axis=2)
    foreground = _foreground_texture(7)
    frames = []
    for n in range(6):
        frame = background.copy()
        frame[40:80, 60 + 4 * n : 100 + 4 * n] = foreground
        frames.append(frame)
    project = _project(tmp_path, "fg", frames)
    box = (52 / width, 36 / height, 56 / width, 48 / height)
    results = {}
    for weighting in ("uniform", "center", "histogram"):
        result = track_region(
            project,
            tmp_path,
            "main",
            "v",
            "c",
            box,
            step=1,
            weighting=weighting,
        )
        assert result["lost_at"] is None
        assert result["weighting"] == weighting
        clip = _tracked_clip(project, result)
        values = _channel(clip, "mask_x")
        assert len(values) == 6
        assert values[0] == pytest.approx(80 / width)
        results[weighting] = values
    # The box is mostly foreground; unweighted features are dominated by the
    # static textured background while both weightings follow the moving target.
    assert results["uniform"][-1] == pytest.approx(80 / width, abs=0.015)
    assert results["center"][-1] == pytest.approx(100 / width, abs=0.01)
    assert results["histogram"][-1] == pytest.approx(100 / width, abs=0.01)
    assert results["center"][2] > results["uniform"][2] + 0.015
    assert results["histogram"][2] > results["uniform"][2] + 0.015


def test_scale_estimation_emits_animated_mask_size_and_rerun_replaces_keys(tmp_path):
    rng = np.random.default_rng(11)
    texture = cv2.resize(
        rng.integers(0, 256, (12, 12, 3)).astype(np.uint8),
        (120, 120),
        interpolation=cv2.INTER_NEAREST,
    )
    frames = []
    for n in range(12):
        frame = np.full((120, 160, 3), 25, np.uint8)
        size = round(40 * (1 + 0.05 * n))
        image = cv2.resize(texture, (size, size), interpolation=cv2.INTER_LINEAR)
        x, y = 80 - size // 2, 60 - size // 2
        frame[y : y + size, x : x + size] = image
        frames.append(frame)
    project = _project(tmp_path, "zoom", frames)
    box = (60 / 160, 40 / 120, 40 / 160, 40 / 120)
    result = track_region(
        project, tmp_path, "main", "v", "c", box, step=1, weighting="center", scale=True
    )
    assert result["lost_at"] is None
    assert result["scale"] is True
    clip = _tracked_clip(project, result)
    xs, ys = _channel(clip, "mask_x"), _channel(clip, "mask_y")
    widths, heights = _channel(clip, "mask_w"), _channel(clip, "mask_h")
    assert len(xs) == len(ys) == len(widths) == len(heights) == 12
    assert xs[-1] == pytest.approx(80 / 160, abs=0.015)
    assert ys[-1] == pytest.approx(60 / 120, abs=0.015)
    assert widths[0] == pytest.approx(0.25)
    assert heights[0] == pytest.approx(40 / 120)
    assert widths[-1] == pytest.approx(62 / 160, abs=0.03)
    assert heights[-1] == pytest.approx(62 / 120, abs=0.04)
    assert widths[-1] > 1.25 * widths[0]
    assert heights[-1] > 1.25 * heights[0]
    assert all(widths[i] < widths[i + 1] for i in range(11))
    assert all(heights[i] < heights[i + 1] for i in range(11))
    # A rerun over the same range replaces mask_x/y/w/h keys instead of clashing.
    tracked = apply(project, *result["operations"])
    rerun = track_region(
        tracked, tmp_path, "main", "v", "c", box, step=1, weighting="center", scale=True
    )
    reclip = _tracked_clip(tracked, rerun)
    assert len(reclip.picture.keys) == 48
    assert _frames(reclip, "mask_w") == list(range(12))
    # Without scale, only position keys are emitted and point keys remain last.
    plain = track_region(project, tmp_path, "main", "v", "c", box, step=1)
    plain_clip = _tracked_clip(project, plain)
    assert _channel(plain_clip, "mask_w") == []
    assert plain_clip.picture.keys[-2].channel == "mask_x"
    assert plain_clip.picture.keys[-1].channel == "mask_y"


def test_occlusion_resume_anchors_chain_segments_and_skip_gap(tmp_path):
    background = np.full((100, 160, 3), 30, np.uint8)
    texture = _foreground_texture(9, size=32)
    frames = []
    for n in range(12):
        frame = background.copy()
        if 5 <= n <= 7:
            frame[:] = 0
        else:
            x = 20 + 3 * n
            frame[34:66, x : x + 32] = texture
        frames.append(frame)
    project = _project(tmp_path, "occ", frames)
    box = (20 / 160, 34 / 100, 32 / 160, 32 / 100)
    lost = track_region(project, tmp_path, "main", "v", "c", box, step=1)
    assert lost["lost_at"] == 5
    assert len(lost["segments"]) == 1
    lost_clip = _tracked_clip(project, lost)
    assert _frames(lost_clip) == [0, 1, 2, 3, 4]

    resume_box8 = (44 / 160, 34 / 100, 32 / 160, 32 / 100)
    resume_box10 = (50 / 160, 34 / 100, 32 / 160, 32 / 100)
    resumed = track_region(
        project,
        tmp_path,
        "main",
        "v",
        "c",
        box,
        step=1,
        resume_at=[(8, resume_box8), (10, resume_box10)],
    )
    assert resumed["lost_at"] is None
    assert [segment["start"] for segment in resumed["segments"]] == [0, 8, 10]
    assert [segment["lost_at"] for segment in resumed["segments"]] == [5, None, None]
    assert resumed["segments"][0]["resumed"] is False
    assert resumed["segments"][1]["resumed"] is True
    assert resumed["segments"][2]["resumed"] is True
    assert resumed["resumed"] == [8, 10]
    clip = _tracked_clip(project, resumed)
    assert _frames(clip) == [0, 1, 2, 3, 4, 8, 9, 10, 11]
    values = dict(zip(_frames(clip), _channel(clip, "mask_x"), strict=True))
    assert values[4] == pytest.approx((20 + 12 + 16) / 160, abs=0.01)
    assert values[8] == pytest.approx((44 + 16) / 160, abs=1e-6)
    assert values[9] == pytest.approx((44 + 16 + 3) / 160, abs=0.01)
    assert values[11] == pytest.approx((50 + 16 + 3) / 160, abs=0.01)
    assert all(frame not in values for frame in (5, 6, 7))

    with pytest.raises(ValueError, match="weighting"):
        track_region(project, tmp_path, "main", "v", "c", box, weighting="radial")
    with pytest.raises(ValueError, match="outside tracking range"):
        track_region(project, tmp_path, "main", "v", "c", box, resume_at=[(12, None)])
    with pytest.raises(ValueError, match="Duplicate resume frame"):
        track_region(project, tmp_path, "main", "v", "c", box, resume_at=[8, 8])


def test_track_region_cli_accepts_repeated_resume_at_and_scale(tmp_path, capsys):
    background = np.full((100, 160, 3), 30, np.uint8)
    texture = _foreground_texture(9, size=32)
    frames = []
    for n in range(12):
        frame = background.copy()
        if 5 <= n <= 7:
            frame[:] = 0
        else:
            x = 20 + 3 * n
            frame[34:66, x : x + 32] = texture
        frames.append(frame)
    project = _project(tmp_path, "occ", frames)
    store = Store(tmp_path / "project.osc.json")
    store.create(project)
    code = main(
        [
            "-p",
            str(store.path),
            "track-region",
            "v",
            "c",
            "0.125",
            "0.34",
            "0.2",
            "0.32",
            "--start",
            "0",
            "--end",
            "12",
            "--step",
            "1",
            "--weighting",
            "center",
            "--scale",
            "--resume-at",
            "8",
            "0.275",
            "0.34",
            "0.2",
            "0.32",
        ]
    )
    assert code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["lost_at"] is None
    assert result["scale"] is True
    assert [segment["start"] for segment in result["segments"]] == [0, 8]
    assert result["segments"][0]["lost_at"] == 5
    clip = _tracked_clip(store.load(), result)
    assert _frames(clip) == [0, 1, 2, 3, 4, 8, 9, 10, 11]
    assert len(_channel(clip, "mask_w")) == 9
    assert _channel(clip, "mask_h")[-1] == pytest.approx(32 / 100, abs=0.02)


def test_mask_size_keys_validate_and_animate_composited_mask():
    with pytest.raises(ValueError, match="Mask size key"):
        Picture(mask=Mask(), keys=[Key(channel="mask_w", frame=0, value=0)])
    with pytest.raises(ValueError, match="Mask size key"):
        Picture(mask=Mask(), keys=[Key(channel="mask_h", frame=0, value=1.2)])
    with pytest.raises(ValueError, match="Mask key requires a mask"):
        Picture(keys=[Key(channel="mask_w", frame=0, value=0.5)])
    picture = Picture(
        mask=Mask(shape="rectangle", action="clip", width=0.2, height=0.2),
        keys=[
            Key(channel="mask_w", frame=0, value=0.2),
            Key(channel="mask_h", frame=0, value=0.2),
            Key(channel="mask_w", frame=10, value=0.8),
            Key(channel="mask_h", frame=10, value=0.8),
        ],
    )
    assert picture.at("mask_w", 5, 0.2) == pytest.approx(0.5)
    base = np.zeros((100, 100, 3), np.uint8)
    source = np.full((100, 100, 3), 255, np.uint8)
    small = layer(base, source, picture, 0, Path("."))
    large = layer(base, source, picture, 10, Path("."))
    assert small[..., 0].astype(bool).sum() == 21 * 21
    assert large[..., 0].astype(bool).sum() == 81 * 81
