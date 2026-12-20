import shutil
import subprocess
from fractions import Fraction

import cv2
import numpy as np
import pytest
from PIL import Image

from openscissors import Clip, FrameRange, Project, Sequence, Track
from openscissors.edit import Visual
from openscissors.effects import Key, Picture
from openscissors.media import probe
from openscissors.model import ProtectedRange
from openscissors.repair import (
    RepairRequest,
    ResumeAnchor,
    TrackCorrection,
    apply_repair,
    before_after_loop,
    inspect_repair,
    plan_repair,
    remove_repair,
)
from openscissors.store import ConflictError, Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

W, H, FPS, FRAMES = 160, 90, 30, 48


def _encode(root, name, raw):
    path = root / f"{name}.mkv"
    temp = root / f"{name}.raw"
    temp.write_bytes(raw)
    subprocess.check_call(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{W}x{H}",
            "-r",
            str(FPS),
            "-i",
            str(temp),
            "-c:v",
            "ffv1",
            str(path),
        ]
    )
    temp.unlink()
    return path


def _texture(seed, height, width, low=140, high=240):
    return np.random.default_rng(seed).integers(low, high, (height, width, 3), dtype=np.uint8)


def scene_parallax():
    background = np.random.default_rng(1).integers(18, 70, (H, W, 3), dtype=np.uint8)
    patch = _texture(2, 18, 24)
    raw = bytearray()
    for n in range(FRAMES):
        image = background.copy()
        xs = np.arange(W)
        stripe = (np.sin((xs + n * 0.25) * 0.25) * 18 + 35).astype(np.uint8)
        image = np.clip(
            image.astype(np.int16) + stripe[None, :, None], 0, 255
        ).astype(np.uint8)
        cx, cy = int(round(30 + 1.2 * n)), int(round(35 + 0.2 * n))
        x0, y0 = cx - 12, cy - 9
        if 0 <= x0 and x0 + 24 <= W and 0 <= y0 and y0 + 18 <= H:
            image[y0 : y0 + 18, x0 : x0 + 24] = patch
        raw.extend(image.tobytes())
    return bytes(raw)


def scene_foliage():
    leaves = np.random.default_rng(5).integers(40, 210, (H + 40, W + 100, 3), dtype=np.uint8)
    leaves = cv2.GaussianBlur(leaves, (5, 5), 0)
    target = _texture(9, 18, 28, 170, 255)
    raw = bytearray()
    for n in range(FRAMES):
        sx = (2 * n) % 100
        sy = int(14 + 8 * np.sin(n * 0.6)) % 40
        image = leaves[sy : sy + H, sx : sx + W].copy()
        cx = int(round(34 + 0.8 * n))
        x0, y0 = cx - 14, 40 - 9
        if 0 <= x0 and x0 + 28 <= W:
            image[y0 : y0 + 18, x0 : x0 + 28] = target
        raw.extend(image.tobytes())
    return bytes(raw)


def scene_occlusion():
    background = np.random.default_rng(3).integers(20, 60, (H, W, 3), dtype=np.uint8)
    target = _texture(4, 18, 24)
    raw = bytearray()
    for n in range(FRAMES):
        image = background.copy()
        image[35:53, 50:74] = target
        if 10 <= n < 22:
            image[0:90, 30:120] = 230
        raw.extend(image.tobytes())
    return bytes(raw)


def scene_crossing():
    background = np.full((H, W, 3), 35, dtype=np.uint8)
    target_a = _texture(11, 20, 28, 150, 250)
    target_b = np.zeros((20, 28, 3), dtype=np.uint8)
    target_b[:, :, 2] = _texture(12, 20, 28, 120, 230)[:, :, 0]
    target_b[:, :, 0] = 20
    raw = bytearray()
    for n in range(FRAMES):
        image = background.copy()
        ax, bx = int(round(20 + 3.0 * n)), int(round(140 - 3.0 * n))
        for cx, patch in ((bx, target_b), (ax, target_a)):
            x0, y0 = cx - 14, 35
            if 0 <= x0 and x0 + 28 <= W:
                image[y0 : y0 + 20, x0 : x0 + 28] = patch
        raw.extend(image.tobytes())
    return bytes(raw)


def _project(root, name, raw, *, alt=False):
    root.mkdir(parents=True, exist_ok=True)
    path = _encode(root, name, raw)
    asset = probe(name, path).model_copy(update={"path": path.name})
    tracks = [
        Track(
            id="V1",
            kind="video",
            clips=(
                Clip(
                    id="base",
                    asset=name,
                    span=FrameRange(start=0, end=FRAMES),
                    source_in=Fraction(0),
                    picture=Picture(),
                ),
            ),
        )
    ]
    if alt:
        tracks.append(
            Track(
                id="Alt",
                kind="video",
                clips=(
                    Clip(
                        id="alt",
                        asset=name,
                        span=FrameRange(start=0, end=FRAMES),
                        source_in=Fraction(0),
                        picture=Picture(x=0.5, y=0.5, scale=0.5),
                    ),
                ),
            )
        )
    sequence = Sequence(
        id="main", width=W, height=H, fps=FPS, tracks=tuple(tracks)
    )
    return Project(assets=(asset,), sequences=(sequence,)), asset


def _replace_target_picture(project, picture, *, locked=False):
    sequence = project.sequence("main")
    track = sequence.tracks[0]
    clip = track.clips[0].model_copy(update={"picture": picture})
    track = track.model_copy(update={"clips": (clip,), "locked": locked})
    sequence = sequence.model_copy(update={"tracks": (track,)})
    return project.model_copy(update={"sequences": (sequence,)})


def _mask_map(plan):
    result = {}
    for key in plan["patch"]["picture"]["keys"]:
        result.setdefault(key["channel"], {})[key["frame"]] = key["value"]
    return result


def test_repair_plan_geometry_handles_and_before_after_loop(tmp_path):
    project, asset = _project(tmp_path, "parallax", scene_parallax())
    store = Store(tmp_path / "project.osc.json")
    before = store.create(project)
    region = (0.25, 0.3, 0.2, 0.2)
    coerced = RepairRequest(
        track="V1", clip_id="base", region=list(region), span=[12, 36]
    )
    assert coerced.region == region
    assert coerced.span == FrameRange(start=12, end=36)
    request = RepairRequest(
        track="V1",
        clip_id="base",
        region=region,
        span=FrameRange(start=12, end=36),
        source_offset=Fraction(1, 5),
        feather=0.03,
        padding=0.01,
        mask_shape="ellipse",
        fade_in=6,
        fade_out=6,
        label="Remove baked label",
    )
    plan = plan_repair(before, tmp_path, request)
    assert plan["dry_run"] is True and plan["applied"] is False
    assert plan["revision"] == 0 and plan["projected_revision"] == 1
    assert plan["changed"] is True
    assert [op["op"] for op in plan["operations"]] == ["track", "place"]
    assert plan["operations"][0]["track"] == "V1-repair"
    assert plan["track"]["patch_track"] == "V1-repair"
    assert plan["patch"]["asset"] == asset.id
    assert plan["patch"]["track"] == "V1-repair"
    assert plan["patch"]["span"] == {"start": 12, "end": 36}
    assert plan["patch"]["source_clip"] == "base"
    assert plan["patch"]["source_offset"] == "1/5"
    assert plan["patch"]["source_box_origin"] == "mapped"
    for actual, expected in zip(
        plan["patch"]["source_box"], (0.24, 0.29, 0.22, 0.22), strict=True
    ):
        assert actual == pytest.approx(expected, abs=1e-6)
    mask = plan["patch"]["mask"]
    assert mask["shape"] == "ellipse" and mask["action"] == "clip"
    assert mask["x"] == pytest.approx(0.35, abs=1e-6)
    assert mask["y"] == pytest.approx(0.4, abs=1e-6)
    assert mask["width"] == pytest.approx(0.22, abs=1e-6)
    assert mask["height"] == pytest.approx(0.22, abs=1e-6)
    assert mask["feather"] == 0.03
    assert plan["patch"]["picture"]["x"] == pytest.approx(0.5)
    assert plan["patch"]["picture"]["y"] == pytest.approx(0.5)
    opacity = _mask_map(plan)["opacity"]
    assert plan["patch"]["opacity"]["fade_in"] == 6
    assert plan["patch"]["opacity"]["fade_out"] == 6
    assert plan["patch"]["opacity"]["keys"] == [
        {"frame": 12, "value": 0.0},
        {"frame": 18, "value": 1.0},
        {"frame": 30, "value": 1.0},
        {"frame": 35, "value": 0.0},
    ]
    assert opacity == {0: 0.0, 6: 1.0, 18: 1.0, 23: 0.0}
    samples = plan["before_after"]["sample_frames"]
    sample_frames = {sample["frame"] for sample in samples}
    assert {12, 18, 30, 35} <= sample_frames
    assert samples[0]["opacity"] == 0.0 and samples[-1]["opacity"] == 0.0
    assert any(sample["opacity"] == 1.0 for sample in samples)
    assert plan["before_after"]["full_fade"] is True
    handles = plan["patch"]["handles"]
    assert handles["source_in"] == "3/5" and handles["source_out"] == "7/5"
    assert handles["asset_duration"] == "8/5"
    assert handles["before_seconds"] == "3/5" and handles["after_seconds"] == "1/5"
    assert handles["before_frames"] == 18 and handles["after_frames"] == 6
    assert handles["requested_offset"] == "1/5" and handles["in_bounds"] is True
    inspect_hints = [hint for hint in plan["hints"] if hint["action"] == "inspect"]
    assert inspect_hints and inspect_hints[0]["optional"] is True
    assert inspect_hints[0]["kind"] == "sheet"

    dry = apply_repair(store, request, dry_run=True)
    assert dry["applied"] is False and dry["revision"] == 0
    assert store.load().revision == 0
    assert not (tmp_path / ".osc" / "editorial" / "repair.json").exists()

    applied = apply_repair(store, request)
    assert applied["applied"] is True and applied["changed"] is True
    assert applied["revision"] == 1 and applied["undo_available"] is True
    after = store.load()
    lane = next(track for track in after.sequence("main").tracks if track.id == "V1-repair")
    clip = lane.clips[0]
    assert clip.id == applied["instance"]
    assert clip.asset == asset.id
    assert (clip.span.start, clip.span.end) == (12, 36)
    assert clip.source_in == Fraction(3, 5)
    assert clip.picture.mask.shape == "ellipse"
    assert clip.picture.mask.feather == 0.03
    assert clip.picture.mask.x == pytest.approx(0.35, abs=1e-6)
    assert [(key.channel, key.frame, key.value) for key in clip.picture.keys] == [
        ("opacity", 0, 0.0),
        ("opacity", 6, 1.0),
        ("opacity", 18, 1.0),
        ("opacity", 23, 0.0),
    ]
    assert next(
        c for c in after.sequence("main").tracks[0].clips if c.id == "base"
    ).picture == Picture()
    repeat = apply_repair(store, request)
    assert repeat["applied"] is False and repeat["changed"] is False
    assert repeat["revision"] == 1
    with pytest.raises(ConflictError):
        apply_repair(store, request, expected=0)
    found = inspect_repair(after, tmp_path)
    assert found["kind"] == "repair_instances" and found["count"] == 1
    entry = found["instances"][0]
    assert entry["id"] == applied["instance"] and entry["exists"] is True
    assert entry["label"] == "Remove baked label"
    assert entry["manual_overrides"] == []
    assert inspect_repair(after, tmp_path, search="baked")["count"] == 1

    output = tmp_path / "loop.png"
    loop = before_after_loop(
        before,
        after,
        tmp_path,
        output,
        span=FrameRange(start=12, end=36),
        animation=True,
    )
    assert loop["kind"] == "before_after_loop"
    assert loop["span"] == {"start": 12, "end": 36}
    assert loop["loop"]["loop"] == 0 and loop["loop"]["duration_ms"] == 250
    frames = [row["frame"] for row in loop["frames"]]
    assert frames[0] == 12 and frames[-1] == 35
    assert set(frames) >= {12, 18, 30, 35}
    assert loop["output"] == str(output) and output.is_file()
    gif_path = output.with_suffix(".gif")
    assert gif_path.is_file()
    assert loop["changed_frames"] and loop["changed_frames"] != loop["identical_frames"]
    assert all("mean_abs_diff" in row for row in loop["frames"])
    with Image.open(output) as image:
        assert image.format == "PNG" and image.width > 0
    with Image.open(gif_path) as image:
        assert getattr(image, "n_frames", 1) == len(frames)
    with pytest.raises(FileExistsError):
        before_after_loop(before, after, tmp_path, output, animation=True)
    again = before_after_loop(
        before, after, tmp_path, output, animation=True, overwrite=True
    )
    assert again["loop"] == loop["loop"]

    # Perspective patch with an explicit source box and rotated target reuse the mask.
    corners = ((0.25, 0.3), (0.75, 0.3), (0.7, 0.7), (0.3, 0.7))
    corner_request = RepairRequest(
        track="V1",
        clip_id="base",
        region=region,
        span=FrameRange(start=12, end=24),
        source_offset=Fraction(1, 5),
        corners=corners,
        source_box=(0.2, 0.2, 0.5, 0.5),
        shift=(0.0, 0.0),
    )
    corner_plan = plan_repair(before, tmp_path, corner_request)
    assert corner_plan["patch"]["source_box_origin"] == "explicit"
    assert corner_plan["patch"]["picture"]["corners"] == [list(pt) for pt in corners]
    assert corner_plan["patch"]["mask"]["x"] == pytest.approx(0.45)
    assert corner_plan["patch"]["mask"]["width"] == pytest.approx(0.5)
    rotated = _replace_target_picture(project, Picture(rotation=45))
    rotated_plan = plan_repair(
        rotated,
        tmp_path,
        RepairRequest(
            track="V1",
            clip_id="base",
            region=region,
            span=FrameRange(start=12, end=24),
            source_offset=Fraction(1, 5),
            source_box=(0.2, 0.2, 0.5, 0.5),
        ),
    )
    assert rotated_plan["patch"]["picture"]["rotation"] == 45


def test_repair_tracking_parallax_foliage_occlusion_crossing(tmp_path):
    # Parallax background with a faster moving target.
    project, _ = _project(tmp_path / "parallax", "parallax", scene_parallax())
    region = ((30 - 12) / W, (35 - 9) / H, 24 / W, 18 / H)
    plan = plan_repair(
        project,
        tmp_path / "parallax",
        RepairRequest(
            track="V1",
            clip_id="base",
            region=region,
            span=FrameRange(start=0, end=30),
            source_offset=Fraction(1, 5),
            feather=0.03,
            track_target=True,
            track_step=2,
            track_weighting="center",
        ),
    )
    tracking = plan["patch"]["tracking"]
    assert tracking["lost_at"] is None and tracking["keys"] >= 10
    keys = _mask_map(plan)
    last = max(keys["mask_x"])
    assert keys["mask_x"][0] == pytest.approx(30 / W, abs=0.03)
    assert keys["mask_x"][last] == pytest.approx((30 + 1.2 * last) / W, abs=0.05)
    assert keys["mask_y"][last] == pytest.approx((35 + 0.2 * last) / H, abs=0.05)
    assert keys["mask_x"][last] > keys["mask_x"][0] + 0.1
    assert tracking["segments"][0]["start"] == 0
    assert tracking["segments"][0]["end"] >= last

    # Moving foliage with opposite drift: center and histogram weighting both track.
    (tmp_path / "foliage").mkdir()
    project, _ = _project(tmp_path / "foliage", "foliage", scene_foliage())
    region = ((34 - 14) / W, (40 - 9) / H, 28 / W, 18 / H)
    for weighting in ("center", "histogram"):
        plan = plan_repair(
            project,
            tmp_path / "foliage",
            RepairRequest(
                track="V1",
                clip_id="base",
                region=region,
                span=FrameRange(start=0, end=30),
                source_offset=Fraction(1, 5),
                feather=0.03,
                track_target=True,
                track_step=2,
                track_weighting=weighting,
            ),
        )
        tracking = plan["patch"]["tracking"]
        assert tracking["lost_at"] is None and tracking["keys"] >= 10
        keys = _mask_map(plan)
        last = max(keys["mask_x"])
        assert keys["mask_x"][0] == pytest.approx(34 / W, abs=0.03)
        assert keys["mask_x"][last] == pytest.approx((34 + 0.8 * last) / W, abs=0.05)
        assert keys["mask_x"][last] > keys["mask_x"][0] + 0.05

    # Occlusion detects loss, keeps manual correction keys and suggests fallbacks.
    (tmp_path / "occlusion").mkdir()
    project, _ = _project(
        tmp_path / "occlusion", "occlusion", scene_occlusion(), alt=True
    )
    region = ((50 - 12) / W, (35 - 9) / H, 24 / W, 18 / H)
    lost_request = RepairRequest(
        track="V1",
        clip_id="base",
        region=region,
        span=FrameRange(start=0, end=32),
        source_offset=Fraction(1, 5),
        feather=0.03,
        track_target=True,
        track_step=2,
        corrections=(TrackCorrection(frame=26, x=0.1, y=0.15, width=0.25, height=0.2),),
    )
    lost_plan = plan_repair(project, tmp_path / "occlusion", lost_request)
    tracking = lost_plan["patch"]["tracking"]
    assert tracking["lost_at"] is not None and tracking["lost_at"] < 10
    losses = [hint for hint in lost_plan["hints"] if hint["action"] == "tracking_lost"]
    assert len(losses) == 1 and "manual keys are kept" in losses[0]["message"]
    options = {option["action"]: option for option in losses[0]["options"]}
    assert {"narrow_range", "resume_tracking", "alternate_source"} <= set(options)
    assert options["narrow_range"]["span"] == {
        "start": 0,
        "end": tracking["lost_at"],
    }
    assert options["resume_tracking"]["resume_at"][0]["frame"] == tracking["lost_at"]
    assert any(row["clip"] == "alt" for row in options["alternate_source"]["options"])
    keys = _mask_map(lost_plan)
    assert keys["mask_x"][26] == pytest.approx(0.225, abs=1e-6)
    assert keys["mask_y"][26] == pytest.approx(0.25, abs=1e-6)
    assert keys["mask_w"][26] == pytest.approx(0.25, abs=1e-6)
    assert keys["mask_h"][26] == pytest.approx(0.2, abs=1e-6)
    assert lost_plan["corrections"] == [26]

    resumed_request = RepairRequest(
        track="V1",
        clip_id="base",
        region=region,
        span=FrameRange(start=0, end=32),
        source_offset=Fraction(1, 5),
        feather=0.03,
        track_target=True,
        track_step=2,
        resume_at=(
            ResumeAnchor(
                frame=24,
                box=((50 - 12) / W, (35 - 9) / H, 24 / W, 18 / H),
            ),
        ),
    )
    resumed_plan = plan_repair(project, tmp_path / "occlusion", resumed_request)
    resumed = resumed_plan["patch"]["tracking"]
    assert resumed["resumed"] == [24] and resumed["lost_at"] is None
    assert len(resumed["segments"]) == 2
    assert resumed["segments"][0]["lost_at"] is not None
    assert resumed["segments"][1]["resumed"] is True
    assert resumed["segments"][1]["start"] == 24 and resumed["segments"][1]["end"] == 32
    assert 24 in _mask_map(resumed_plan)["mask_x"]

    # Crossing subject: track the foreground target through the crossing.
    (tmp_path / "crossing").mkdir()
    project, _ = _project(tmp_path / "crossing", "crossing", scene_crossing())
    region = ((20 - 14) / W, (35 - 10) / H, 28 / W, 20 / H)
    plan = plan_repair(
        project,
        tmp_path / "crossing",
        RepairRequest(
            track="V1",
            clip_id="base",
            region=region,
            span=FrameRange(start=0, end=30),
            source_offset=Fraction(1, 5),
            feather=0.03,
            track_target=True,
            track_step=2,
        ),
    )
    tracking = plan["patch"]["tracking"]
    assert tracking["lost_at"] is None and tracking["keys"] >= 10
    keys = _mask_map(plan)
    last = max(keys["mask_x"])
    assert keys["mask_x"][0] == pytest.approx(20 / W, abs=0.03)
    assert keys["mask_x"][last] == pytest.approx((20 + 3.0 * last) / W, abs=0.05)
    assert keys["mask_x"][last] > 0.55


def test_repair_ownership_reset_removal_and_rejections(tmp_path):
    project, asset = _project(tmp_path, "ownership", scene_parallax())
    region = (0.25, 0.3, 0.2, 0.2)
    request = RepairRequest(
        track="V1",
        clip_id="base",
        region=region,
        span=FrameRange(start=12, end=36),
        source_offset=Fraction(1, 5),
        feather=0.03,
    )

    # Protected ranges reject the batch atomically and leave the project untouched.
    sequence = project.sequence("main").model_copy(
        update={
            "protected": (
                ProtectedRange(id="keep", span=FrameRange(start=0, end=48), label="Keep"),
            )
        }
    )
    protected_project = project.model_copy(update={"sequences": (sequence,)})
    protected_store = Store(tmp_path / "protected.osc.json")
    protected_store.create(protected_project)
    with pytest.raises(ValueError, match="[Pp]rotected"):
        apply_repair(protected_store, request)
    assert protected_store.load() == protected_project
    assert protected_store.load().revision == 0

    # Reject ambiguous or destructive repair requests.
    with pytest.raises(ValueError, match="identical pixels"):
        plan_repair(
            project,
            tmp_path,
            RepairRequest(
                track="V1",
                clip_id="base",
                region=region,
                span=FrameRange(start=12, end=36),
                source_offset=0,
            ),
        )
    with pytest.raises(ValueError, match="animates geometry"):
        plan_repair(
            _replace_target_picture(
                project,
                Picture(keys=(Key(channel="x", frame=0, value=0.6, ease="linear"),)),
            ),
            tmp_path,
            request,
        )
    with pytest.raises(ValueError, match="rotated"):
        plan_repair(
            _replace_target_picture(project, Picture(rotation=45)), tmp_path, request
        )
    with pytest.raises(ValueError, match="locked"):
        plan_repair(
            _replace_target_picture(project, Picture(), locked=True), tmp_path, request
        )
    with pytest.raises(ValueError, match="corners"):
        plan_repair(
            project,
            tmp_path,
            request.model_copy(update={"corners": ((0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8))}),
        )
    with pytest.raises(ValueError, match="shift"):
        plan_repair(
            project,
            tmp_path,
            request.model_copy(
                update={
                    "corners": ((0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)),
                    "source_box": (0.2, 0.2, 0.5, 0.5),
                    "shift": (0.01, 0.0),
                }
            ),
        )
    with pytest.raises(ValueError, match="handles"):
        plan_repair(
            project,
            tmp_path,
            request.model_copy(update={"source_offset": Fraction(1)}),
        )

    store = Store(tmp_path / "project.osc.json")
    store.create(project)
    first = apply_repair(store, request)
    assert first["applied"] is True and first["revision"] == 1
    applied = store.load()
    clip = next(
        clip
        for track in applied.sequence("main").tracks
        if track.id == "V1-repair"
        for clip in track.clips
    )

    # Undo removes the ordinary operation; reapplying rebuilds the same instance.
    undone = store.undo(expected=1)
    assert undone.revision == 2
    assert not any(
        track.id == "V1-repair" for track in undone.sequence("main").tracks
    )
    reapplied = apply_repair(store, request, expected=2)
    assert reapplied["applied"] is True and reapplied["revision"] == 3
    assert reapplied["instance"] == first["instance"]

    # A manual picture change is preserved across reapply until reset.
    current = store.load()
    clip = next(
        clip
        for track in current.sequence("main").tracks
        if track.id == "V1-repair"
        for clip in track.clips
    )
    manual_x = 0.77
    store.commit(
        Visual(
            track="V1-repair",
            clip_id=clip.id,
            settings=clip.picture.model_copy(update={"x": manual_x}),
        ),
        expected=3,
    )
    preserved = apply_repair(store, request, expected=4)
    assert preserved["applied"] is False and preserved["revision"] == 4
    assert preserved["manual_overrides"] == [
        {
            "path": f"sequences/main/tracks/V1-repair/clips/{clip.id}/picture/x",
            "generated": 0.5,
            "current": manual_x,
        }
    ]
    with_override = store.load()
    kept = next(
        clip
        for track in with_override.sequence("main").tracks
        if track.id == "V1-repair"
        for clip in track.clips
    )
    assert kept.picture.x == manual_x

    reset = apply_repair(store, request, reset=["picture/x"], expected=4)
    assert reset["applied"] is True and reset["revision"] == 5
    assert reset["reset"] == [
        f"sequences/main/tracks/V1-repair/clips/{clip.id}/picture/x"
    ]
    reset_project = store.load()
    reset_clip = next(
        clip
        for track in reset_project.sequence("main").tracks
        if track.id == "V1-repair"
        for clip in track.clips
    )
    assert reset_clip.picture.x == pytest.approx(0.5)

    # reset works through undo/redo of the same request without duplicate assets.
    again = apply_repair(store, request, expected=5)
    assert again["applied"] is False and store.load().revision == 5
    with pytest.raises(ConflictError, match="Expected revision 1"):
        apply_repair(store, request, expected=1)

    # Manual changes block removal; forcing removal cleans the sidecar and hints a tidy.
    store.commit(
        Visual(
            track="V1-repair",
            clip_id=reset_clip.id,
            settings=reset_clip.picture.model_copy(update={"y": 0.61}),
        ),
        expected=5,
    )
    with pytest.raises(ValueError, match="manual changes"):
        remove_repair(store, first["instance"])
    removed = remove_repair(store, first["instance"], force=True)
    assert removed["changed"] is True and removed["revision"] == 7
    assert removed["removed_overrides"]
    final = store.load()
    emptied = next(
        track for track in final.sequence("main").tracks if track.id == "V1-repair"
    )
    assert emptied.clips == ()
    assert any(hint["action"] == "tidy_track" for hint in removed["hints"])
    assert inspect_repair(final, tmp_path)["count"] == 0
    # A removed instance can be reapplied as a fresh ordinary edit.
    recreated = apply_repair(store, request, expected=7)
    assert recreated["applied"] is True and recreated["revision"] == 8
    assert recreated["instance"] == first["instance"]
    assert asset.id == "ownership"


def test_repair_cli_and_mcp_surfaces(tmp_path):
    import asyncio
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project, _ = _project(tmp_path, "parallax", scene_parallax())
    store = Store(tmp_path / "project.osc.json")
    store.create(project)

    request = {
        "track": "V1",
        "clip_id": "base",
        "region": {"x": 0.25, "y": 0.3, "width": 0.2, "height": 0.2},
        "span": {"start": 12, "end": 24},
        "source_offset": "1/5",
        "feather": 0.03,
        "label": "MCP repair",
    }

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(store.path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(
            read, write
        ) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            empty = await call(
                "query", kind="moments", options={"action": "repair_inspect"}
            )
            assert empty["count"] == 0 and empty["revision"] == 0
            dry = await call(
                "edit", action="repair", request=request, dry_run=True
            )
            assert dry["applied"] is False and dry["projected_revision"] == 1
            applied = await call(
                "edit", action="repair", request=request, expected_revision=0
            )
            assert applied["applied"] is True and applied["revision"] == 1
            instance = applied["instance"]
            found = await call(
                "query", kind="moments", options={"action": "repair_inspect"}
            )
            assert found["count"] == 1 and found["instances"][0]["id"] == instance
            loop = await call(
                "inspect",
                diagnostic="editorial",
                options={
                    "action": "before_after_loop",
                    "before": "rev:0",
                    "output": "before-after.png",
                    "span": {"start": 12, "end": 24},
                    "overwrite": True,
                },
            )
            assert (tmp_path / "before-after.png").is_file()
            assert loop["changed_frames"]
            removed = await call(
                "edit",
                action="repair",
                instance=instance,
                expected_revision=1,
            )
            assert removed["changed"] is True and removed["revision"] == 2
            assert store.load().revision == 2
            gone = await call(
                "query", kind="moments", options={"action": "repair_inspect"}
            )
            assert gone["count"] == 0
            sheet = await call(
                "inspect",
                output="sheet.png",
                window={"start": 12, "end": 14},
                diagnostic="editorial",
                options={
                    "action": "contact_sheet",
                    "frames": [12, 13],
                    "columns": 2,
                    "tile_width": 80,
                    "labels": False,
                    "overwrite": True,
                },
            )
            assert (tmp_path / "sheet.png").is_file() and sheet["frames"]
            classified = await call(
                "query",
                kind="moments",
                options={
                    "action": "classify_region",
                    "frame": 12,
                    "region": [0.25, 0.3, 0.2, 0.2],
                },
            )
            assert classified["revision"] == 2
            selected = await call(
                "query",
                kind="moments",
                options={"action": "select", "clip_id": "base", "frame": 12},
            )
            assert selected["count"] >= 1

    asyncio.run(exercise())
