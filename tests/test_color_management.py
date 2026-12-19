import json
import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.color_management import (
    COLOR_ENGINE,
    LIMITATIONS,
    ClipAssignment,
    ColorSpaceSpec,
    ColorTransformSpec,
    DisplayTransform,
    ToneMap,
    WorkingSpace,
    analyze_transform,
    apply_clip_transforms,
    apply_store_transforms,
    classify_media_info,
    color_manifest,
    default_lut_relative,
    evaluate_transform,
    inspect_color,
    inspect_media_metadata,
    parse_cube_text,
    preset_transform,
    resolve_under_root,
    session_color_metadata,
    spec_digest,
    spec_warnings,
    transfer_decode,
    transfer_encode,
    verify_lut_artifact,
    verify_managed_project,
    verify_managed_render,
    write_lut,
)
from openscissors.media import render
from openscissors.store import ConflictError, Store
from openscissors.video import frames

HAS_FFMPEG = all(shutil.which(item) for item in ("ffmpeg", "ffprobe"))


def _linear_to_srgb_spec():
    return ColorTransformSpec(
        name="linear-to-srgb",
        source=ColorSpaceSpec(transfer="linear", primaries="rec709"),
        working=WorkingSpace(name="linear-rec709"),
        display=DisplayTransform(
            transfer="srgb",
            primaries="rec709",
            tone_map=ToneMap(operator="clip"),
        ),
    )


def _image_project(tmp_path, name, values, *, transfer=None, color=None, width=64, height=48):
    image = np.full((height, width, 3), 128, dtype=np.uint8)
    count = len(values)
    for x in range(width):
        index = min(count - 1, x * count // width)
        image[:, x, :] = int(values[index])
    Image.fromarray(image).save(tmp_path / f"{name}.png")
    asset = Asset(
        id="fixture",
        kind="image",
        path=f"{name}.png",
        info={
            "width": width,
            "height": height,
            "color": color,
            "transfer": transfer,
            "layout": "full",
        },
    )
    sequence = Sequence(
        id="main",
        width=width,
        height=height,
        fps=24,
        tracks=[
            Track(
                id="V1",
                kind="video",
                clips=[
                    Clip(
                        id="grade",
                        asset="fixture",
                        span=FrameRange(start=0, end=2),
                    )
                ],
            )
        ],
    )
    return Project(assets=[asset], sequences=[sequence]), image


def _frame_array(project, tmp_path, window=None):
    sequence = project.sequence("main")
    iterator = frames(
        project,
        sequence,
        window or FrameRange(start=0, end=1),
        tmp_path,
        preview=True,
    )
    try:
        raw = next(iterator)
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
    return np.frombuffer(raw, dtype=np.uint8).reshape(
        sequence.height, sequence.width, 3
    )


def _patch_values(array, count):
    width = array.shape[1]
    return np.array(
        [
            array[:, min(width - 1, (index * width + width // 2) // count), :].mean(
                axis=0
            )
            for index in range(count)
        ]
    )


@pytest.mark.parametrize(
    "transfer",
    ["linear", "srgb", "rec709", "slog3", "logc3", "pq", "hlg", "gamma22", "gamma24"],
)
def test_transfer_functions_are_monotonic_and_round_trip(transfer):
    codes = np.linspace(0.12, 1.0, 17)
    decoded = transfer_decode(codes, transfer)
    assert np.all(np.diff(decoded) >= -1e-12)
    encoded = transfer_encode(decoded, transfer)
    assert np.all(np.diff(encoded) >= -1e-12)
    tolerance = 5e-4 if transfer == "rec709" else 1e-9
    assert float(np.max(np.abs(encoded - codes))) <= tolerance


def test_documented_log_hdr_transfer_reference_points():
    # S-Log3: 18% linear maps to code 420/1023 by the documented formula.
    assert transfer_decode(np.array([420 / 1023]), "slog3")[0] == pytest.approx(
        0.18, abs=1e-12
    )
    assert transfer_encode(np.array([0.18]), "slog3")[0] * 1023 == pytest.approx(
        420, abs=1e-9
    )
    # Rec.709 leg uses the standard 4.5 slope and 1.099/0.099 curve.
    assert transfer_decode(np.array([0.04]), "rec709")[0] == pytest.approx(
        0.04 / 4.5, abs=1e-12
    )
    assert transfer_encode(np.array([0.5]), "rec709")[0] == pytest.approx(
        1.099 * (0.5**0.45) - 0.099, abs=1e-12
    )
    # LogC3 high branch matches the published constants.
    code = transfer_encode(np.array([0.18]), "logc3")[0]
    assert transfer_decode(np.array([code]), "logc3")[0] == pytest.approx(
        0.18, abs=1e-12
    )
    # PQ maps 100 nits (0.01 of 10000) to a positive low code and round-trips.
    pq_code = transfer_encode(np.array([0.01]), "pq")[0]
    assert 0.0 < pq_code < 0.6
    assert transfer_decode(np.array([pq_code]), "pq")[0] == pytest.approx(
        0.01, abs=1e-9
    )
    # HLG inverse/forward OETF round-trips both sides of the 0.5 break.
    for value in (0.02, 0.5, 0.8):
        encoded = transfer_encode(np.array([value]), "hlg")[0]
        assert transfer_decode(np.array([encoded]), "hlg")[0] == pytest.approx(
            value, abs=1e-12
        )


def test_identity_spec_and_gray_neutrality_across_presets():
    gray = np.tile(np.linspace(0, 1, 33)[:, None], (1, 3))
    identity = evaluate_transform(preset_transform("srgb"), gray)
    assert float(np.max(np.abs(identity - gray))) < 1e-9
    for name in ("srgb", "rec709", "slog3", "logc3", "pq", "hlg"):
        output = evaluate_transform(preset_transform(name), gray)
        assert output.min() >= 0.0
        assert output.max() <= 1.0 + 1e-12
        assert np.max(np.abs(output[:, 0] - output[:, 1])) < 1e-9
        assert np.max(np.abs(output[:, 1] - output[:, 2])) < 1e-9
        assert np.all(np.diff(output[:, 0]) >= -1e-9)


def test_spec_validation_warnings_and_clipping_diagnostics():
    with pytest.raises(ValueError, match="limited/video range is unsupported"):
        ColorSpaceSpec(transfer="srgb", range="limited")
    with pytest.raises(ValueError):
        ToneMap(white_point=0)
    with pytest.raises(ValueError):
        spec_digest(preset_transform("srgb"), 1)
    with pytest.raises(ValueError, match="Unknown color preset"):
        preset_transform("aces")
    mismatched = ColorTransformSpec(
        source=ColorSpaceSpec(transfer="slog3", primaries="rec709")
    )
    warnings = spec_warnings(mismatched)
    assert any("S-Gamut3.Cine" in item for item in warnings)
    hdr_narrow = ColorTransformSpec(
        source=ColorSpaceSpec(transfer="pq", primaries="rec2020"),
        working=WorkingSpace(name="linear-rec709"),
        display=DisplayTransform(
            transfer="srgb", tone_map=ToneMap(operator="clip")
        ),
    )
    warnings = spec_warnings(hdr_narrow)
    assert any("linear Rec.709 working space" in item for item in warnings)
    assert any("clip tone mapping on pq" in item for item in warnings)
    report = analyze_transform(preset_transform("pq"), size=9)
    assert report["gamut_clipped"] is True
    assert any("gamut clipping" in item for item in report["warnings"])
    assert report["limitations"] == list(LIMITATIONS)
    report = analyze_transform(preset_transform("srgb"), size=9)
    assert report["gamut_clipped"] is False
    assert report["highlight_clipped"] is False


def test_pq_reinhard_highlight_rolloff_preserves_neutrality():
    nits = np.array([50.0, 100.0, 203.0, 500.0, 1000.0, 4000.0])
    codes = transfer_encode(nits / 10000.0, "pq")
    output = evaluate_transform(
        preset_transform("pq"), np.tile(codes[:, None], (1, 3))
    )
    levels = output[:, 0] * 255.0
    assert np.all(np.diff(levels) > 0)
    # Reinhard's slope shrinks as code values approach display white.
    assert np.all(np.diff(levels)[1:] < np.diff(levels)[0])
    assert levels[-1] < 255.0
    assert np.max(np.abs(output[:, 0] - output[:, 1])) < 1e-9
    assert np.max(np.abs(output[:, 1] - output[:, 2])) < 1e-9


def test_slog3_gray_transform_is_monotonic():
    stops = np.array([0.01, 0.05, 0.18, 0.4, 0.8])
    codes = transfer_encode(stops, "slog3")
    output = evaluate_transform(
        preset_transform("slog3"), np.tile(codes[:, None], (1, 3))
    )
    levels = output[:, 0] * 255.0
    assert np.all(np.diff(levels) > 0)
    assert 100.0 < levels[2] < 135.0
    assert np.max(np.abs(output[:, 0] - output[:, 1])) < 1e-9


def test_lut_write_verify_cache_corruption_and_path_scoping(tmp_path):
    spec = _linear_to_srgb_spec()
    artifact = write_lut(spec, tmp_path, size=17)
    relative = default_lut_relative(spec, 17)
    assert artifact["relative_path"] == relative
    assert artifact["reused"] is False
    assert artifact["format"] == "openscissors.color.cube/1"
    path = tmp_path / relative
    assert path.is_file()
    sidecar = path.with_name(path.name + ".json")
    assert sidecar.is_file()
    metadata = json.loads(sidecar.read_text(encoding="utf8"))
    assert metadata["engine"] == COLOR_ENGINE
    assert metadata["spec_digest"] == spec_digest(spec, 17)
    assert metadata["size"] == 17

    text = path.read_text(encoding="utf8")
    assert "LUT_3D_SIZE 17" in text
    assert "DOMAIN_MIN 0 0 0" in text
    assert "DOMAIN_MAX 1 1 1" in text
    parsed = parse_cube_text(text)
    assert parsed["size"] == 17
    assert parsed["entries"] == 17**3
    assert parsed["min_value"] >= 0.0
    assert parsed["max_value"] <= 1.0

    again = write_lut(spec, tmp_path, size=17)
    assert again["reused"] is True
    assert again["sha256"] == artifact["sha256"]
    verified = verify_lut_artifact(tmp_path, relative)
    assert verified["ok"] is True
    assert verified["max_abs_error"] == 0.0

    # Tampering is detected by verification and requires explicit overwrite.
    lines = text.splitlines()
    data_index = next(
        index for index, line in enumerate(lines) if line and line[0].isdigit()
    )
    lines[data_index] = "0.500000 0.500000 0.500000"
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    broken = verify_lut_artifact(tmp_path, relative)
    assert broken["ok"] is False
    assert broken["problems"]
    with pytest.raises(FileExistsError):
        write_lut(spec, tmp_path, size=17)
    fixed = write_lut(spec, tmp_path, size=17, overwrite=True)
    assert fixed["reused"] is False
    assert verify_lut_artifact(tmp_path, relative)["ok"] is True

    custom = write_lut(spec, tmp_path, size=5, relative="luts/custom.cube")
    assert (tmp_path / "luts" / "custom.cube").is_file()
    assert verify_lut_artifact(tmp_path, custom["relative_path"])["ok"] is True

    with pytest.raises(ValueError):
        write_lut(spec, tmp_path, relative="../escape.cube")
    with pytest.raises(ValueError):
        write_lut(spec, tmp_path, relative="/tmp/absolute.cube")
    with pytest.raises(ValueError):
        resolve_under_root(tmp_path, "a\\b.cube")
    with pytest.raises(ValueError):
        parse_cube_text("LUT_3D_SIZE 1\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n0 0 0\n")
    with pytest.raises(ValueError):
        parse_cube_text(
            "LUT_3D_SIZE 2\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n0 0 0\n"
        )
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "escape-link"
    if not link.exists():
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        resolve_under_root(tmp_path, "escape-link/lut.cube")


def test_metadata_inspection_is_read_only_and_never_auto_transforms(tmp_path):
    asset = Asset(
        id="hdr",
        duration=1,
        streams=["video"],
        path="hdr.mkv",
        info={
            "width": 3840,
            "height": 2160,
            "color": "bt2020nc",
            "transfer": "smpte2084",
        },
    )
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="hdr-clip",
                                asset="hdr",
                                span=FrameRange(start=0, end=4),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    before = project.model_dump(mode="json")
    classification = classify_media_info(asset.info)
    assert classification["primaries"] == "rec2020"
    assert classification["transfer"] == "pq"
    assert classification["inferred_preset"] == "pq"
    assert classification["supported"] is True
    assert classification["automatic_transform"] is False
    assert classification["suggested_spec"]["source"]["transfer"] == "pq"
    metadata = inspect_media_metadata(project)
    assert metadata[0]["id"] == "hdr"
    assert metadata[0]["metadata"]["transfer"] == "smpte2084"
    assert metadata[0]["classification"]["automatic_transform"] is False

    manifest = color_manifest(project, tmp_path)
    assert manifest["policy"] == "explicit-only"
    assert manifest["automatic_transform"] is False
    assert manifest["transformed"] is False
    assert manifest["clips"][0]["clip_id"] == "hdr-clip"
    assert manifest["clips"][0]["lut"] is None
    assert manifest["clips"][0]["managed"] is False
    assert manifest["problems"] == []
    assert not (tmp_path / ".osc" / "color").exists()
    diagnostics = inspect_color(project, tmp_path)
    assert diagnostics["automatic_transform"] is False
    assert diagnostics["transformed"] is False
    session = session_color_metadata(project, tmp_path)
    assert session["policy"] == "explicit-only"
    assert project.model_dump(mode="json") == before

    unsupported = classify_media_info(
        {"color": "prophoto", "transfer": "smpte2084", "width": 64, "height": 48}
    )
    assert unsupported["supported"] is False
    assert unsupported["suggested_spec"] is None
    assert "color_space=prophoto" in unsupported["unsupported"]
    assert any("not supported" in item for item in unsupported["warnings"])
    missing = classify_media_info({})
    assert missing["supported"] is False
    assert missing["automatic_transform"] is False
    assert any("missing" in item for item in missing["warnings"])


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_linear_fixture_transforms_through_real_renderer_and_encoder(tmp_path):
    values = [0, 18, 36, 64, 96, 128, 160, 192, 224, 255]
    project, source_image = _image_project(
        tmp_path, "linear", values, transfer="linear", color="bt709"
    )
    spec = _linear_to_srgb_spec()
    assert project.sequence("main").tracks[0].clips[0].picture.grade.lut is None

    graded, report = apply_clip_transforms(
        project,
        tmp_path,
        [ClipAssignment(clip_id="grade", transform=spec)],
        lut_size=17,
    )
    assert report["changed"] is True
    assert graded.revision == project.revision + 1
    assert len(report["operations"]) == 1
    assert report["clips"][0]["lut"] == default_lut_relative(spec, 17)
    assert report["clips"][0]["artifact"]["reused"] is False
    # The source project object was not mutated by planning.
    assert project.sequence("main").tracks[0].clips[0].picture.grade.lut is None

    manifest = color_manifest(graded, tmp_path)
    assert manifest["transformed"] is True
    managed = manifest["clips"][0]
    assert managed["managed"] is True
    assert managed["metadata_valid"] is True
    assert managed["spec_digest"] == spec_digest(spec, 17)
    assert manifest["problems"] == []
    assert verify_managed_project(graded, tmp_path)["ok"] is True

    rendered_array = _frame_array(graded, tmp_path)
    verification = verify_managed_render(
        source_image, rendered_array, spec, tolerance=2.0
    )
    assert verification["ok"] is True
    assert verification["neutral_preserved"] is True
    assert verification["max_abs_error"] <= 2.0
    output_patches = _patch_values(rendered_array, len(values))
    assert np.max(np.abs(output_patches[:, 0] - output_patches[:, 1])) <= 1
    assert np.max(np.abs(output_patches[:, 1] - output_patches[:, 2])) <= 1
    assert np.all(np.diff(output_patches[:, 0]) > 0)
    # Linear mid-gray 128/255 encodes near sRGB 188.
    assert 180.0 <= output_patches[5, 0] <= 195.0

    output = tmp_path / "linear-managed.mp4"
    rendered_plan = render(
        graded,
        "main",
        output,
        root=tmp_path,
        window=FrameRange(start=0, end=2),
        preview=True,
        overwrite=True,
    )
    assert rendered_plan.width == 64
    assert rendered_plan.height == 48
    assert output.is_file()
    decoded = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(output),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )
    encoded_frame = np.frombuffer(decoded, dtype=np.uint8).reshape(48, 64, 3)
    encoded_patches = _patch_values(encoded_frame, len(values))
    assert np.max(np.abs(encoded_patches[:, 0] - output_patches[:, 0])) <= 8.0
    assert np.all(np.diff(encoded_patches[:, 0]) > 0)


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_slog3_fixture_renders_monotonic_neutral_log_values(tmp_path):
    linear_stops = np.array([0.01, 0.05, 0.18, 0.4, 0.8])
    codes = transfer_encode(linear_stops, "slog3")
    values = [int(round(float(value) * 255.0)) for value in codes]
    project, source_image = _image_project(
        tmp_path, "slog3", values, transfer="smpte2084", color="bt709"
    )
    spec = preset_transform("slog3")
    graded, report = apply_clip_transforms(
        project,
        tmp_path,
        [{"clip_id": "grade", "transform": spec}],
        lut_size=33,
    )
    assert report["changed"] is True
    rendered_array = _frame_array(graded, tmp_path)
    graded_patches = _patch_values(rendered_array, len(values))
    assert np.all(np.diff(graded_patches[:, 0]) > 0)
    assert np.max(np.abs(graded_patches[:, 0] - graded_patches[:, 1])) <= 2
    assert np.max(np.abs(graded_patches[:, 1] - graded_patches[:, 2])) <= 2
    # 18% stop (third patch) should sit near sRGB mid-gray.
    assert 105.0 <= graded_patches[2, 0] <= 130.0
    check = verify_managed_render(source_image, rendered_array, spec, tolerance=6.0)
    assert check["ok"] is True
    assert check["neutral_preserved"] is True
    assert check["neutral_max_spread"] <= 2.0
    assert verify_managed_project(graded, tmp_path)["ok"] is True


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_pq_hdr_fixture_highlights_roll_off_without_auto_transform(tmp_path):
    nits = np.array([50.0, 100.0, 203.0, 500.0, 1000.0, 4000.0])
    codes = transfer_encode(nits / 10000.0, "pq")
    values = [int(round(float(value) * 255.0)) for value in codes]
    project, source_image = _image_project(
        tmp_path, "pq", values, transfer="smpte2084", color="bt2020nc"
    )
    # Metadata alone is not a transform: render source levels unchanged.
    inspection = color_manifest(project, tmp_path)
    assert inspection["automatic_transform"] is False
    assert inspection["transformed"] is False
    assert inspection["clips"][0]["managed"] is False
    assert not (tmp_path / ".osc" / "color").exists()
    original_array = _frame_array(project, tmp_path)
    original_patches = _patch_values(original_array, len(values))
    assert np.all(np.abs(original_patches - np.array(values)[:, None]) <= 1.0)

    spec = preset_transform("pq")
    graded, report = apply_clip_transforms(
        project,
        tmp_path,
        [ClipAssignment(clip_id="grade", transform=spec)],
        lut_size=17,
    )
    assert report["changed"] is True
    assert any("gamut clipping" in item for item in report["clips"][0]["warnings"])
    rendered_array = _frame_array(graded, tmp_path)
    rendered_patches = _patch_values(rendered_array, len(values))
    levels = rendered_patches[:, 0]
    increments = np.diff(levels)
    assert np.all(increments > 0)
    # Highlight roll-off: increments near white shrink compared with the shoulder.
    assert increments[-1] < increments[0] * 0.7
    assert increments[-2] < increments[0] * 0.7
    assert increments[:2].mean() > increments[-2:].mean() * 1.5
    assert levels[-1] < 254.0
    assert np.max(np.abs(rendered_patches[:, 0] - rendered_patches[:, 1])) <= 1
    assert np.max(np.abs(rendered_patches[:, 1] - rendered_patches[:, 2])) <= 1
    check = verify_managed_render(source_image, rendered_array, spec, tolerance=4.0)
    assert check["ok"] is True
    assert check["neutral_preserved"] is True

    output = tmp_path / "pq-managed.mp4"
    rendered_plan = render(
        graded,
        "main",
        output,
        root=tmp_path,
        window=FrameRange(start=0, end=2),
        preview=True,
        overwrite=True,
    )
    assert rendered_plan.width == 64
    assert rendered_plan.height == 48
    assert output.is_file()
    decoded = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(output),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )
    encoded_frame = np.frombuffer(decoded, dtype=np.uint8).reshape(48, 64, 3)
    encoded_patches = _patch_values(encoded_frame, len(values))
    assert np.all(np.diff(encoded_patches[:, 0]) > 0)
    assert encoded_patches[-1, 0] <= 254.5
    assert np.max(np.abs(encoded_patches[:, 0] - levels)) <= 8.0


def test_apply_validation_errors_optimistic_store_and_warnings(tmp_path):
    project, _ = _image_project(
        tmp_path, "linear", [0, 64, 128, 192, 255], transfer="linear"
    )
    spec = _linear_to_srgb_spec()
    with pytest.raises(ValueError, match="Duplicate assignment"):
        apply_clip_transforms(
            project,
            tmp_path,
            [
                ClipAssignment(clip_id="grade", transform=spec),
                ClipAssignment(clip_id="grade", transform=spec),
            ],
        )
    with pytest.raises(ValueError, match="not A1"):
        apply_clip_transforms(
            project,
            tmp_path,
            [ClipAssignment(clip_id="grade", track="A1", transform=spec)],
        )
    assert not (tmp_path / ".osc" / "color").exists()

    store = Store(tmp_path / "managed.osc.json")
    store.create(project)
    with pytest.raises(ConflictError):
        apply_store_transforms(
            store,
            [ClipAssignment(clip_id="grade", transform=spec)],
            expected=project.revision + 99,
        )
    assert store.load().revision == project.revision
    updated, report = apply_store_transforms(
        store,
        [{"clip_id": "grade", "transform": "slog3"}],
        expected=project.revision,
        lut_size=9,
    )
    assert updated.revision == project.revision + 1
    assert report["changed"] is True
    clip = updated.sequence("main").tracks[0].clips[0]
    assert clip.picture.grade.lut == default_lut_relative(
        preset_transform("slog3"), 9
    )
    # Reapplying the same reference is idempotent and returns a no-op report.
    same, report_same = apply_store_transforms(
        store,
        [{"clip_id": "grade", "transform": "slog3"}],
        expected=updated.revision,
        lut_size=9,
    )
    assert same.revision == updated.revision
    assert report_same["changed"] is False
    assert any("idempotent" in item for item in report_same["warnings"])

    # A different managed LUT requires explicit overwrite approval.
    with pytest.raises(ValueError, match="already has grade.lut"):
        apply_clip_transforms(
            updated,
            tmp_path,
            [ClipAssignment(clip_id="grade", transform=spec)],
        )
    replaced, report_replaced = apply_clip_transforms(
        updated,
        tmp_path,
        [
            ClipAssignment(
                clip_id="grade", transform=spec, overwrite_lut=True
            )
        ],
    )
    assert report_replaced["changed"] is True
    assert replaced.sequence("main").tracks[0].clips[0].picture.grade.lut == (
        default_lut_relative(spec, 17)
    )
    assert any("replaced existing lut" in item for item in report_replaced["warnings"])
    assert verify_managed_project(replaced, tmp_path)["ok"] is True
