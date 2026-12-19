import json
import shutil
import subprocess

import cv2
import numpy as np
import pytest

from openscissors import Asset, Clip, Project, Sequence, Track
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit
from openscissors.media import probe


def _example(relative):
    data = json.loads((BUNDLED_PACKAGES / relative).read_text(encoding="utf8"))
    return data, Project.model_validate(data["project"])


def _apply(data, project, root, *, action="apply", params=None, inputs=None, selection=None, instance=None, reset=None):
    req = data["request"]
    edit = ComponentEdit(
        op="component",
        component=req["component"],
        instance=req.get("instance") if instance is None else instance,
        preset=req.get("preset"),
        selection=req.get("selection", {}) if selection is None else selection,
        inputs=req.get("inputs", {}) if inputs is None else inputs,
        params=req.get("params", {}) if params is None else params,
        action=action,
        reset=reset or (),
    )
    return plan_component(project, root, edit)


def _edit(project, root, component, **kwargs):
    return plan_component(
        project, root, ComponentEdit(op="component", component=component, **kwargs)
    )


def _get(project, path):
    exists, value = get_path_doc(project.model_dump(mode="json"), path)
    assert exists, path
    return value


def _manual(project, path, value):
    doc = project.model_dump(mode="json")
    set_path_doc(doc, path, value)
    return Project.model_validate(doc)


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def test_rhythm_family_packages_are_complete_and_presets_validate():
    ids = {
        "rhythm.action_match",
        "rhythm.beat_montage",
        "rhythm.subject_follow",
        "rhythm.stabilize_crop",
        "rhythm.still_push_pull",
    }
    registry = Registry()
    for component in ids:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert registry.skill(component).startswith(f"# {component}")
        examples = registry.examples(component)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == component
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
        params_class = registry.load_params_class(component)
        assert "properties" in registry.describe(component, ["schema"])["schema"]
        for name in manifest.presets:
            raw = registry.raw_preset_data(component, name)
            assert raw["version"] == 1 and raw["description"]
            params_class.model_validate(raw["params"])


def test_action_match_example_rolls_cut_and_restores_ownership(tmp_path):
    data, project = _example("rhythm/action_match/examples/roll_to_peak.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    track = plan.project.sequence("main").tracks[0]
    assert [(clip.id, clip.span.start, clip.span.end) for clip in track.clips] == [
        ("left", 0, 14),
        ("right", 14, 36),
    ]
    operation = plan.proposal.operations[0]
    assert operation.op == "roll" and operation.frames == 2 and operation.clip_id == "left"
    metadata = plan.instance.metadata
    assert metadata["cuts"][0]["target_cut"] == 14
    assert metadata["matched_cuts"][0]["delta"] == 2
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())

    updated = _edit(
        plan.project,
        tmp_path,
        "rhythm.action_match",
        instance="action-main",
        action="update",
        inputs={"actions": [18]},
    )
    assert updated.instance.metadata["matched_cuts"][0]["target_cut"] == 18
    assert updated.proposal.operations[0].frames == 4
    assert updated.project.sequence("main").tracks[0].clips[0].span.end == 18

    override_path = "sequences/main/tracks/V1/clips/left/picture/opacity"
    manual = _manual(plan.project, override_path, 0.5)
    reapply = _edit(
        manual, tmp_path, "rhythm.action_match", instance="action-main", action="reapply"
    )
    assert not any(
        item["path"].startswith("sequences/main/tracks/V1/clips/left/picture/opacity")
        for item in reapply.report["overrides"]
    )
    assert _get(reapply.project, override_path) == 0.5
    reset = _edit(
        reapply.project,
        tmp_path,
        "rhythm.action_match",
        instance="action-main",
        action="reset",
        reset=("*",),
    )
    assert _get(reset.project, override_path) == 0.5

    deleted = _edit(
        plan.project, tmp_path, "rhythm.action_match", instance="action-main", action="delete"
    )
    assert [(clip.span.end) for clip in deleted.project.sequence("main").tracks[0].clips] == [
        12,
        36,
    ]
    detached = _edit(
        plan.project, tmp_path, "rhythm.action_match", instance="action-main", action="detach"
    )
    assert detached.project.components == ()
    assert detached.project.sequence("main").tracks[0].clips[0].span.end == 14


def test_action_match_fallbacks_and_motion_scoring(tmp_path):
    data, project = _example("rhythm/action_match/examples/roll_to_peak.json")
    static = _apply(
        data, project, tmp_path, inputs={"actions": [60]}
    )
    assert static.proposal.operations == ()
    assert static.instance.metadata["fallback"] is True
    hint = next(hint for hint in static.proposal.hints if hint.kind == "fallback")
    assert "action peak" in hint.reason

    no_peak = _apply(data, project, tmp_path, inputs={})
    assert no_peak.proposal.operations == ()
    assert no_peak.instance.metadata["source"] == "motion"
    assert no_peak.instance.metadata["fallback"] is True

    protected_doc = project.model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "p", "span": {"start": 13, "end": 15}, "tracks": ["V1"]}
    ]
    protected = _apply(data, Project.model_validate(protected_doc), tmp_path)
    assert protected.proposal.operations == ()
    assert protected.instance.metadata["cuts"][0]["fallback_reason"] == "protected"

    locked_doc = project.model_dump(mode="json")
    locked_doc["sequences"][0]["tracks"][0]["locked"] = True
    locked = _apply(data, Project.model_validate(locked_doc), tmp_path)
    assert locked.proposal.operations == ()
    assert locked.instance.metadata["cuts"][0]["fallback_reason"] == "locked_track"


def test_beat_montage_example_update_delete_and_observations(tmp_path):
    data, project = _example("rhythm/beat_montage/examples/promo.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    montage = next(track for track in seq.tracks if track.id == "Montage")
    assert [clip.asset for clip in montage.clips] == ["s1", "s2", "s1"]
    assert [clip.span.length for clip in montage.clips] == [12, 12, 12]
    assert all(clip.picture.fit == "cover" for clip in montage.clips)
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())

    override_path = "sequences/main/tracks/Montage/clips/montage-main-shot-1/picture/opacity"
    owned_path = "sequences/main/tracks/Montage/clips/montage-main-shot-1/picture"
    manual = _manual(plan.project, override_path, 0.4)
    reapply = _edit(
        manual, tmp_path, "rhythm.beat_montage", instance="montage-main", action="reapply"
    )
    assert any(
        item["path"] == owned_path and item["restored"] is True
        for item in reapply.report["overrides"]
    )
    assert _get(reapply.project, override_path) == 0.4

    updated = _edit(
        plan.project,
        tmp_path,
        "rhythm.beat_montage",
        instance="montage-main",
        action="update",
        params={"max_shots": 1},
    )
    assert updated.instance.metadata["shot_count"] == 1
    new_seq = updated.project.sequence("main")
    assert len([track for track in new_seq.tracks if track.id == "Montage"]) == 1
    assert [clip.id for clip in next(t for t in new_seq.tracks if t.id == "Montage").clips] == [
        "montage-main-shot-1"
    ]

    deleted = _edit(
        plan.project, tmp_path, "rhythm.beat_montage", instance="montage-main", action="delete"
    )
    assert not any(track.id == "Montage" for track in deleted.project.sequence("main").tracks)
    assert deleted.project.components == ()
    detached = _edit(
        plan.project, tmp_path, "rhythm.beat_montage", instance="montage-main", action="detach"
    )
    assert detached.project.components == ()
    assert any(track.id == "Montage" for track in detached.project.sequence("main").tracks)

    obs_project = Project(
        assets=[
            Asset(id="s1", kind="solid", solid="#112233"),
            Asset(id="music", path="music.wav", duration=2, streams=["audio"]),
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="A1",
                        kind="audio",
                        clips=[Clip(id="a", asset="music", span={"start": 0, "end": 48})],
                    )
                ],
            )
        ],
        observations=[
            {"id": "b1", "kind": "beat", "asset": "music", "start": "1/2"},
            {"id": "b2", "kind": "beat", "asset": "music", "start": "1"},
        ],
    )
    observed = _edit(
        obs_project,
        tmp_path,
        "rhythm.beat_montage",
        instance="montage-obs",
        inputs={"sources": ["s1"]},
        action="apply",
    )
    assert observed.instance.metadata["beat_source"] == "observations"
    assert observed.instance.metadata["intervals"] == [[12, 24]]
    assert observed.instance.metadata["shot_count"] == 1
    assert observed.instance.metadata["fallback"] is False


def test_beat_montage_fallbacks_and_validation(tmp_path):
    project = Project(
        assets=[
            Asset(id="s1", kind="solid", solid="#112233"),
            Asset(id="short", path="short.mov", duration="1/4", streams=["video"]),
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[Clip(id="c", asset="s1", span={"start": 0, "end": 24})],
                    )
                ],
            )
        ],
    )
    fallback = _edit(
        project, tmp_path, "rhythm.beat_montage", instance="montage-none", action="apply"
    )
    assert fallback.proposal.operations == ()
    assert fallback.instance.metadata["fallback"] is True
    assert any(hint.fallback for hint in fallback.proposal.hints)

    with pytest.raises(ValueError, match="start_beat_index"):
        _edit(
            project,
            tmp_path,
            "rhythm.beat_montage",
            instance="montage-bad",
            inputs={"beats": [0, 12], "sources": ["s1"]},
            params={"start_beat_index": 5},
            action="apply",
        )
    with pytest.raises(ValueError, match="shorter than the beat interval"):
        _edit(
            project,
            tmp_path,
            "rhythm.beat_montage",
            instance="montage-short",
            inputs={"beats": [0, 12, 24], "sources": ["short"]},
            action="apply",
        )
    empty_project = Project(
        assets=[Asset(id="s1", kind="solid", solid="#112233")],
        sequences=[Sequence(id="main", fps=24, tracks=[])],
    )
    with pytest.raises(ValueError, match="requires inputs.sources"):
        _edit(
            empty_project,
            tmp_path,
            "rhythm.beat_montage",
            instance="montage-no-src",
            inputs={"beats": [0, 12]},
            action="apply",
        )


def test_subject_follow_example_fill_scale_update_and_restore(tmp_path):
    data, project = _example("rhythm/subject_follow/examples/precomputed.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["fill_adjusted"] is True
    assert metadata["required_scale"] == pytest.approx(1.25)
    clip = plan.project.sequence("main").tracks[0].clips[0]
    assert clip.picture.fit == "cover"
    assert clip.picture.scale == pytest.approx(1.25)
    x_keys = [key for key in clip.picture.keys if key.channel == "x"]
    y_keys = [key for key in clip.picture.keys if key.channel == "y"]
    assert [key.frame for key in x_keys] == [0, 23]
    assert x_keys[0].value == pytest.approx(0.625)
    assert x_keys[1].value == pytest.approx(0.375)
    assert [key.value for key in y_keys] == pytest.approx([0.5, 0.5])
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())

    updated = _edit(
        plan.project,
        tmp_path,
        "rhythm.subject_follow",
        instance="follow-main",
        action="update",
        params={"zoom": 1.5, "smoothing_frames": 4, "anchor_x": 0.4},
    )
    assert updated.instance.metadata["scale"] == pytest.approx(1.5)
    assert updated.instance.metadata["smoothed"] is True
    assert updated.instance.metadata["anchor"] == [0.4, 0.5]
    assert _get(
        updated.project, "sequences/main/tracks/V1/clips/shot/picture/scale"
    ) == pytest.approx(1.5)

    crop_path = "sequences/main/tracks/V1/clips/shot/picture/crop"
    manual = _manual(plan.project, crop_path, [0.1, 0.1, 0.9, 0.9])
    reapply = _edit(
        manual, tmp_path, "rhythm.subject_follow", instance="follow-main", action="reapply"
    )
    assert reapply.report["overrides"] == []
    assert _get(reapply.project, crop_path) == [0.1, 0.1, 0.9, 0.9]

    deleted = _edit(
        plan.project, tmp_path, "rhythm.subject_follow", instance="follow-main", action="delete"
    )
    restored = deleted.project.sequence("main").tracks[0].clips[0]
    assert restored.picture.fit == "contain"
    assert restored.picture.scale == 1.0
    assert restored.picture.keys == ()


def test_subject_follow_errors_and_stabilize_example(tmp_path):
    data, project = _example("rhythm/subject_follow/examples/precomputed.json")
    with pytest.raises(ValueError, match="recorded media clip"):
        _apply(data, project, tmp_path, inputs={})
    with pytest.raises(ValueError, match="duplicate frame"):
        _apply(
            data,
            project,
            tmp_path,
            inputs={"track": [{"frame": 0, "x": 0.4, "y": 0.5}, {"frame": 0, "x": 0.6, "y": 0.5}]},
        )
    with pytest.raises(ValueError, match="not owned"):
        with_key = _manual(
            project,
            "sequences/main/tracks/V1/clips/shot/picture/keys",
            [{"channel": "x", "frame": 0, "value": 0.5, "ease": "linear"}],
        )
        _apply(data, with_key, tmp_path)
    with pytest.raises(ValueError, match="frame edge"):
        _apply(data, project, tmp_path, params={"anchor_x": 1.0}, inputs={"track": [{"frame": 0, "x": 0.0, "y": 0.5}]})

    stab_data, stab_project = _example("rhythm/stabilize_crop/examples/trajectory.json")
    plan = _apply(stab_data, stab_project, tmp_path)
    _assert_expected(stab_data, plan)
    metadata = plan.instance.metadata
    assert metadata["reference"] == pytest.approx([0.5, 0.5])
    assert metadata["max_excursion"] == pytest.approx(0.03)
    assert metadata["required_scale"] == pytest.approx(1.0 / 0.94)
    clip = plan.project.sequence("main").tracks[0].clips[0]
    assert clip.picture.scale == pytest.approx(1.0 / 0.94)
    x_keys = [key for key in clip.picture.keys if key.channel == "x"]
    assert x_keys[1].value < 0.5 and x_keys[2].value > 0.5

    subtle = _edit(
        plan.project,
        tmp_path,
        "rhythm.stabilize_crop",
        instance="stabilize-main",
        action="update",
        params={"strength": 0.5, "smoothing_frames": 0},
    )
    assert subtle.instance.metadata["strength"] == 0.5
    assert subtle.instance.metadata["max_excursion"] == pytest.approx(0.015)
    assert subtle.instance.metadata["fill_adjusted"] is True
    assert subtle.instance.metadata["required_scale"] == pytest.approx(1.0 / 0.97)
    assert subtle.project.sequence("main").tracks[0].clips[0].picture.scale == pytest.approx(1.0 / 0.97)

    deleted = _edit(
        plan.project, tmp_path, "rhythm.stabilize_crop", instance="stabilize-main", action="delete"
    )
    restored = deleted.project.sequence("main").tracks[0].clips[0]
    assert restored.picture.fit == "contain"
    assert restored.picture.keys == ()


def test_still_push_pull_example_presets_fill_and_errors(tmp_path):
    data, project = _example("rhythm/still_push_pull/examples/still.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    clip = plan.project.sequence("main").tracks[0].clips[0]
    scale_keys = [key for key in clip.picture.keys if key.channel == "scale"]
    assert [(key.frame, key.value, key.ease) for key in scale_keys] == [
        (0, 1.0, "smooth"),
        (47, 1.12, "linear"),
    ]
    assert clip.picture.fit == "cover"
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())

    pan = _edit(
        project,
        tmp_path,
        "rhythm.still_push_pull",
        instance="push-pan",
        preset="pan-across",
        action="apply",
    )
    assert pan.instance.metadata["fill_adjusted"] is False
    assert pan.instance.metadata["direction"] == "pan"
    assert pan.instance.metadata["start_scale"] == pytest.approx(1.3)
    assert pan.instance.metadata["end_scale"] == pytest.approx(1.3)
    assert pan.instance.metadata["start_focus"] == [0.4, 0.5]

    bumped = _edit(
        project,
        tmp_path,
        "rhythm.still_push_pull",
        instance="push-bump",
        params={"start_scale": 1.0, "end_scale": 1.0, "start_x": 0.4, "end_x": 0.6},
        action="apply",
    )
    assert bumped.instance.metadata["fill_adjusted"] is True
    assert bumped.instance.metadata["start_scale"] == pytest.approx(1.25)
    assert bumped.instance.metadata["end_scale"] == pytest.approx(1.25)

    updated = _edit(
        plan.project,
        tmp_path,
        "rhythm.still_push_pull",
        instance="push-main",
        action="update",
        preset="pull-out",
    )
    assert updated.instance.metadata["direction"] == "pull"
    assert updated.instance.metadata["end_scale"] == 1.0

    override_path = "sequences/main/tracks/V1/clips/shot/picture/opacity"
    manual = _manual(plan.project, override_path, 0.75)
    reapply = _edit(
        manual, tmp_path, "rhythm.still_push_pull", instance="push-main", action="reapply"
    )
    assert reapply.report["overrides"] == []
    assert _get(reapply.project, override_path) == 0.75

    deleted = _edit(
        plan.project, tmp_path, "rhythm.still_push_pull", instance="push-main", action="delete"
    )
    restored = deleted.project.sequence("main").tracks[0].clips[0]
    assert restored.picture.fit == "contain"
    assert restored.picture.keys == ()

    with pytest.raises(ValueError, match="needs motion"):
        _apply(
            data,
            project,
            tmp_path,
            params={"start_scale": 1.0, "end_scale": 1.0, "start_x": 0.5, "end_x": 0.5},
        )
    with pytest.raises(ValueError, match="frame edge"):
        _apply(data, project, tmp_path, params={"start_x": 0.0})
    one_frame_doc = project.model_dump(mode="json")
    one_frame_doc["sequences"][0]["tracks"][0]["clips"][0]["span"] = {"start": 0, "end": 1}
    with pytest.raises(ValueError, match="at least two frames"):
        _apply(data, Project.model_validate(one_frame_doc), tmp_path)


@pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required for synthetic tracking media",
)
def test_subject_follow_automatic_tracking_on_synthetic_media(tmp_path):
    rng = np.random.default_rng(7)
    height, width, frames = 64, 80, 9
    base = rng.integers(0, 255, (height, width, 3), dtype=np.uint8)
    path = tmp_path / "move.mkv"
    process = subprocess.Popen(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{width}x{height}", "-r", "10", "-i", "-",
            "-c:v", "ffv1", str(path),
        ],
        stdin=subprocess.PIPE,
    )
    for index in range(frames):
        matrix = np.float32([[1, 0, index], [0, 1, 0]])
        frame = cv2.warpAffine(
            base, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE
        )
        process.stdin.write(np.ascontiguousarray(frame).tobytes())
    process.stdin.close()
    assert process.wait() == 0
    asset = probe("move", path)
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=10,
                width=width,
                height=height,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[Clip(id="c", asset="move", span={"start": 0, "end": frames})],
                    )
                ],
            )
        ],
    )
    plan = _edit(
        project,
        tmp_path,
        "rhythm.subject_follow",
        instance="auto-follow",
        selection={"clips": ["c"]},
        params={"sampling_step": 2, "weighting": "uniform", "fill_frame": True},
        action="apply",
    )
    metadata = plan.instance.metadata
    assert metadata["point_source"] == "tracking"
    assert metadata["point_count"] >= 2
    assert metadata["key_count"] == metadata["point_count"] * 2
    clip = plan.project.sequence("main").tracks[0].clips[0]
    assert clip.picture.fit == "cover"
    assert clip.picture.scale >= 1.0
