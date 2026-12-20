import json
import shutil
import subprocess
from fractions import Fraction

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit, RetimeSegments

HAS_FFMPEG = all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe"))


def _load_example(relative: str):
    path = BUNDLED_PACKAGES / relative
    data = json.loads(path.read_text(encoding="utf8"))
    return data, Project.model_validate(data["project"])


def _apply(data, project, root, *, selection=None, inputs=None, params=None, action="apply", instance=None):
    request = dict(data["request"])
    request.pop("component")
    request.pop("preset", None)
    request.pop("instance", None)
    request.pop("selection", None)
    request.pop("inputs", None)
    request.pop("params", None)
    component = data["request"]["component"]
    if instance is not None:
        request["instance"] = instance
    edit = ComponentEdit(
        op="component",
        component=component,
        instance=data["request"].get("instance") if instance is None else instance,
        preset=data["request"].get("preset"),
        selection=selection if selection is not None else data["request"].get("selection", {}),
        inputs=inputs if inputs is not None else data["request"].get("inputs", {}),
        params=params if params is not None else data["request"].get("params", {}),
        action=action,
    )
    return plan_component(project, root, edit)


def _edit(project, root, **kwargs):
    return plan_component(project, root, ComponentEdit(op="component", **kwargs))


def _manual(project: Project, path: str, value) -> Project:
    doc = project.model_dump(mode="json")
    set_path_doc(doc, path, value)
    return Project.model_validate(doc)


def _get(project: Project, path: str):
    exists, value = get_path_doc(project.model_dump(mode="json"), path)
    assert exists, path
    return value


def _assert_expected(data, plan):
    assert data.get("expected")
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


# ---------------------------------------------------------------------------
# audio.duck
# ---------------------------------------------------------------------------


def test_audio_duck_example_preserves_base_keys_and_roundtrips(tmp_path):
    data, project = _load_example("audio/duck/examples/interview.json")
    base_keys = [{"at": "0", "gain_db": -2.0}]
    project = _manual(
        project, "sequences/main/tracks/music/mix/gain_keys", base_keys
    )
    plan = _apply(data, project, tmp_path)
    metadata = plan.instance.metadata
    assert metadata["voice_track"] == "voice"
    assert metadata["music_track"] == "music"
    assert metadata["speech_regions"] == [["1/2", "5/4"], ["3/2", "2"]]
    assert metadata["sample_boundaries"] == [19200, 23040, 108000, 136800]
    assert metadata["music_gain_keys"] == 5
    assert metadata["first_gain_db"] == -2.0
    assert metadata["ducked_gain_db"] == -10.0
    assert metadata["base_keys"] == 1
    assert metadata["fallback"] is False
    operation = plan.proposal.operations[0]
    assert operation.op == "mix" and operation.track == "music"
    keys = _get(plan.project, "sequences/main/tracks/music/mix/gain_keys")
    assert len(keys) == metadata["music_gain_keys"]
    assert keys[0] == {"at": "0", "gain_db": -2.0}
    assert any(item["gain_db"] == -10.0 for item in keys)
    assert plan.project.model_dump(mode="json") == json.loads(
        plan.project.model_dump_json()
    )
    assert plan.project.components[0].fields[0].existed is True
    assert plan.project.components[0].fields[0].original == base_keys
    # The original manual keys survive when the generated envelope is deleted.
    deleted = _edit(
        plan.project, tmp_path, instance="duck-main", action="delete"
    )
    assert _get(deleted.project, "sequences/main/tracks/music/mix/gain_keys") == base_keys
    assert deleted.project.components == ()


def test_audio_duck_ownership_update_manual_override_reset_detach_and_delete(tmp_path):
    data, project = _load_example("audio/duck/examples/interview.json")
    applied = _apply(data, project, tmp_path)
    path = "sequences/main/tracks/music/mix/gain_keys"
    manual_keys = [{"at": "1/2", "gain_db": -3.5}]
    manual = _manual(applied.project, path, manual_keys)
    overridden = _edit(manual, tmp_path, instance="duck-main", action="reapply")
    assert overridden.report["overrides"]
    assert overridden.report["overrides"][0]["path"] == path
    assert overridden.report["overrides"][0]["current"] == manual_keys
    assert overridden.report["overrides"][0]["retained"] == _get(applied.project, path)
    assert overridden.report["overrides"][0]["restored"] is True
    assert _get(overridden.project, path) == manual_keys
    # A parameter update keeps the manual field unless reset is requested.
    updated = _edit(
        manual,
        tmp_path,
        instance="duck-main",
        action="update",
        params={"reduction_db": 12, "lead_ms": 50},
    )
    assert _get(updated.project, path) == manual_keys
    assert updated.instance.metadata["ducked_gain_db"] == -12.0
    assert updated.instance.params["reduction_db"] == 12.0
    assert updated.report["overrides"][0]["restored"] is True
    # Resetting that path regenerates the envelope with the updated parameters.
    reset = _edit(
        updated.project,
        tmp_path,
        instance="duck-main",
        action="reset",
        reset=(path,),
    )
    assert reset.report["reset"] == [path]
    assert not reset.report["overrides"]
    regenerated = _get(reset.project, path)
    assert len(regenerated) == reset.instance.metadata["music_gain_keys"]
    assert min(item["gain_db"] for item in regenerated) == -12.0
    assert reset.instance.metadata["ducked_gain_db"] == -12.0
    # Reset-all (no explicit paths) also regenerates manual keys.
    manual2 = _manual(reset.project, path, manual_keys)
    reset_all = _edit(
        manual2, tmp_path, instance="duck-main", action="reset"
    )
    assert _get(reset_all.project, path) == regenerated
    # Detach drops instance bookkeeping while retaining generated keys.
    detached = _edit(
        reset_all.project, tmp_path, instance="duck-main", action="detach"
    )
    assert detached.project.components == ()
    assert _get(detached.project, path) == regenerated
    # Delete on a fresh apply removes the generated gain keys.
    deleted = _edit(
        applied.project, tmp_path, instance="duck-main", action="delete"
    )
    assert _get(deleted.project, path) == []
    assert deleted.project.components == ()
    # Delete preserves manually edited keys.
    preserved = _edit(manual, tmp_path, instance="duck-main", action="delete")
    assert _get(preserved.project, path) == manual_keys
    assert any(item.get("reason") == "modified" for item in preserved.report["preserved"])


def test_audio_duck_explicit_speech_seconds_skips_fallback_and_roles_shorthand(tmp_path):
    data, project = _load_example("audio/duck/examples/interview.json")
    plain = project.model_dump(mode="json")
    plain["observations"] = []
    no_obs = Project.model_validate(plain)
    edit = ComponentEdit(
        op="component",
        component="audio.duck",
        instance="duck-explicit",
        selection={"voice": "voice", "music": "music"},
        speech_seconds=(("1/4", "1/2"),),
    )
    plan = plan_component(no_obs, tmp_path, edit)
    assert plan.instance.metadata["speech_regions"] == [["1/4", "1/2"]]
    assert plan.instance.metadata["fallback"] is False
    assert not any(hint.fallback for hint in plan.proposal.hints)
    assert not plan.proposal.tasks
    # Without observations or explicit speech regions the clip span is the fallback.
    fallback = _apply(
        {
            **data,
            "request": {**data["request"], "selection": {"voice": "voice", "music": "music"}},
        },
        no_obs,
        tmp_path,
    )
    assert fallback.instance.metadata["fallback"] is True
    assert fallback.instance.metadata["speech_regions"] == [["0", "6"]]
    assert any(hint.kind == "fallback" and hint.fallback for hint in fallback.proposal.hints)
    assert fallback.proposal.tasks[0].asset == "mic"
    assert fallback.proposal.tasks[0].provider == "vad"
    # Missing or duplicate roles are rejected explicitly.
    one_track = Project(
        assets=[
            Asset(id="mic", path="mic.wav", duration=2, streams=["audio"]),
        ],
        sequences=[
            Sequence(
                id="main",
                tracks=[
                    Track(
                        id="voice",
                        kind="audio",
                        clips=[
                            Clip(
                                id="v",
                                asset="mic",
                                span=FrameRange(start=0, end=24),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    with pytest.raises(ValueError, match="distinct voice and music"):
        _edit(one_track, tmp_path, component="audio.duck", instance="bad")


# ---------------------------------------------------------------------------
# dialogue.tighten
# ---------------------------------------------------------------------------


def test_dialogue_tighten_example_keeps_handoff_and_marked_pause(tmp_path):
    data, project = _load_example("dialogue/tighten/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["removed_frames"] == 49
    assert metadata["kept"] == {"marked_pause": 1, "speaker_handoff": 1}
    assert metadata["fallback"] is False
    assert len(metadata["edits"]) == 1
    edit = metadata["edits"][0]
    assert (edit["cut_start"], edit["cut_end"]) == (35, 84)
    assert edit["handles"]["before_frames"] >= 4
    assert edit["handles"]["after_frames"] >= 4
    operation = plan.proposal.operations[0]
    assert operation.op == "range" and operation.mode == "extract"
    assert [span.model_dump() for span in operation.spans] == [
        {"start": 35, "end": 84}
    ]
    assert set(operation.tracks) == {"V1", "A1"}
    assert any(hint.kind == "room_tone" for hint in plan.proposal.hints)
    assert any(hint.kind == "review" for hint in plan.proposal.hints)
    # The resulting linked media survives JSON roundtripping.
    assert Project.model_validate_json(plan.project.model_dump_json()) == plan.project


def test_dialogue_tighten_gap_controls_remove_more_when_blockers_disabled(tmp_path):
    data, project = _load_example("dialogue/tighten/examples/interview.json")
    relaxed = _apply(
        data,
        project,
        tmp_path,
        params={"keep_speaker_handoffs": False, "keep_marked_pauses": False},
    )
    assert relaxed.instance.metadata["removed_frames"] == 177
    assert len(relaxed.instance.metadata["edits"]) == 3
    assert relaxed.instance.metadata["kept"] == {}
    assert relaxed.instance.metadata["kept_speaker_handoffs"] == 0
    assert relaxed.instance.metadata["kept_marked_pauses"] == 0
    assert [span.length for span in relaxed.proposal.operations[0].spans] == [
        49,
        28,
        100,
    ]

    only_speaker_relaxed = _apply(
        data, project, tmp_path, params={"keep_speaker_handoffs": False}
    )
    assert only_speaker_relaxed.instance.metadata["removed_frames"] == 77
    assert only_speaker_relaxed.instance.metadata["kept"] == {"marked_pause": 1}


def test_dialogue_tighten_respects_laughter_breath_protection_and_ripple_guard(tmp_path):
    data, project = _load_example("dialogue/tighten/examples/interview.json")
    doc = project.model_dump(mode="json")
    doc["sequences"][0]["markers"] = [
        {"id": "laugh", "kind": "event", "at": 50, "text": "laugh"},
        {"id": "breath", "kind": "event", "at": 200, "text": "breath"},
    ]
    marked = Project.model_validate(doc)
    plan = _apply(data, marked, tmp_path)
    assert plan.instance.metadata["removed_frames"] == 0
    assert plan.instance.metadata["kept"] == {
        "marked_breath": 1,
        "marked_laughter": 1,
        "speaker_handoff": 1,
    }
    assert plan.proposal.operations == ()
    assert plan.project.components[0].id == "tighten-main"

    doc = project.model_dump(mode="json")
    doc["sequences"][0]["protected"] = [
        {
            "id": "gap-protect",
            "span": {"start": 40, "end": 50},
            "label": "important segment",
            "tracks": ["V1", "A1"],
        }
    ]
    protected = Project.model_validate(doc)
    plan = _apply(data, protected, tmp_path)
    assert plan.instance.metadata["removed_frames"] == 0
    assert plan.instance.metadata["kept"]["protected"] == 1

    # A protection later in the timeline also pins frames: an earlier extraction
    # would ripple protected content, so the edit is skipped conservatively.
    doc = project.model_dump(mode="json")
    doc["sequences"][0]["protected"] = [
        {
            "id": "late",
            "span": {"start": 300, "end": 320},
            "label": "credits lockup",
            "tracks": ["V1"],
        }
    ]
    late = Project.model_validate(doc)
    plan = _apply(data, late, tmp_path)
    assert plan.proposal.operations == ()
    assert plan.instance.metadata["kept"]["protected"] >= 1


def test_dialogue_tighten_without_observations_falls_back_and_requests_vad(tmp_path):
    data, project = _load_example("dialogue/tighten/examples/interview.json")
    doc = project.model_dump(mode="json")
    doc["observations"] = []
    fallback = _apply(data, Project.model_validate(doc), tmp_path)
    metadata = fallback.instance.metadata
    assert metadata["fallback"] is True
    assert fallback.proposal.operations == ()
    assert any(
        hint.kind == "fallback" and hint.fallback
        for hint in fallback.proposal.hints
    )
    assert [(task.asset, task.provider, task.stream) for task in fallback.proposal.tasks] == [
        ("cam", "vad", "audio")
    ]


# ---------------------------------------------------------------------------
# dissolve.motion
# ---------------------------------------------------------------------------


def test_dissolve_motion_example_and_ownership_flows(tmp_path):
    data, project = _load_example("dissolve/motion/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["master_audio_continuous"] is True
    assert metadata["cut_count"] == 1 and metadata["applied_cut_count"] == 1
    cut = metadata["cuts"][0]
    assert cut["cut"] == 36 and cut["applied_frames"] == 6
    assert cut["window"] == {"start": 33, "end": 39}
    assert cut["requested_frames"] == 6 and cut["fallback"] is False
    operation = plan.proposal.operations[0]
    assert operation.op == "transition"
    assert operation.clip_id == "right"
    transition = operation.value
    assert (
        transition.kind,
        transition.frames,
        transition.ease,
        transition.blend,
        transition.feather,
    ) == ("dissolve", 6, "linear", "linear", 0.0)
    assert plan.project.sequence("main").tracks[0].clips[1].transition == transition
    # Timeline cut timing is untouched.
    assert plan.project.sequence("main").tracks[0].clips[1].span.start == 36
    assert (
        plan.project.sequence("main").tracks[0].clips[0].span.end
        == plan.project.sequence("main").tracks[0].clips[1].span.start
    )
    path = "sequences/main/tracks/V1/clips/right/transition"
    manual_value = {
        "kind": "dissolve",
        "frames": 2,
        "color": "#000000",
        "ease": "out",
        "blend": "display",
        "feather": 0.0,
    }
    manual = _manual(plan.project, path, manual_value)
    reapply = _edit(manual, tmp_path, instance="dissolve-cut", action="reapply")
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path)["frames"] == 2
    assert _get(reapply.project, path)["ease"] == "out"
    reset = _edit(
        reapply.project, tmp_path, instance="dissolve-cut", action="reset", reset=(path,)
    )
    assert reset.report["reset"] == [path]
    assert _get(reset.project, path)["frames"] == 6
    assert _get(reset.project, path)["ease"] == "linear"
    updated = _edit(
        plan.project,
        tmp_path,
        instance="dissolve-cut",
        action="update",
        params={"frames": 4, "blend": "display", "ease": "smooth"},
    )
    assert updated.instance.preset == "six-frame"
    assert updated.instance.params["frames"] == 4
    assert updated.instance.metadata["transition_frames"] == 4
    assert _get(updated.project, path)["blend"] == "display"
    assert _get(updated.project, path)["ease"] == "smooth"
    detached = _edit(updated.project, tmp_path, instance="dissolve-cut", action="detach")
    assert detached.project.components == ()
    assert _get(detached.project, path)["frames"] == 4
    deleted = _edit(plan.project, tmp_path, instance="dissolve-cut", action="delete")
    assert _get(deleted.project, path) is None
    assert deleted.project.sequence("main").tracks[0].clips[1].transition is None
    preserved = _edit(manual, tmp_path, instance="dissolve-cut", action="delete")
    assert _get(preserved.project, path)["frames"] == 2
    assert any(item.get("reason") == "modified" for item in preserved.report["preserved"])


def test_dissolve_motion_short_handles_suggest_shorter_or_skip(tmp_path):
    data, project = _load_example("dissolve/motion/examples/interview.json")
    doc = project.model_dump(mode="json")
    # No incoming handle before the cut leaves room only for a one-frame dissolve.
    doc["sequences"][0]["tracks"][0]["clips"][1]["source_in"] = "0"
    no_handle = Project.model_validate(doc)
    fallback = _apply(data, no_handle, tmp_path)
    cut = fallback.instance.metadata["cuts"][0]
    assert cut["requested_frames"] == 6 and cut["applied_frames"] == 1
    assert cut["fallback"] is True
    assert fallback.proposal.operations[0].value.frames == 1
    hint = next(hint for hint in fallback.proposal.hints if hint.kind == "fallback")
    assert hint.details["suggested_frames"] == 1
    assert "only 1 frames" in hint.reason.lower()

    skipped = _apply(
        data, no_handle, tmp_path, params={"allow_shorter": False}
    )
    assert skipped.proposal.operations == ()
    assert skipped.instance.metadata["cuts"][0]["applied_frames"] == 0
    assert skipped.instance.metadata["applied_cut_count"] == 0
    hint = next(hint for hint in skipped.proposal.hints if hint.kind == "fallback")
    assert hint.details["suggested_frames"] == 1
    assert "run update with frames=1" in hint.reason


def test_dissolve_motion_multiple_cuts_selection_and_protection(tmp_path):
    project = Project(
        assets=[
            Asset(id=name, path=f"{name}.mov", duration=3, streams=["video"])
            for name in ("a", "b", "c")
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="a",
                                asset="a",
                                span=FrameRange(start=0, end=24),
                            ),
                            Clip(
                                id="b",
                                asset="b",
                                source_in="1/2",
                                span=FrameRange(start=24, end=48),
                            ),
                            Clip(
                                id="c",
                                asset="c",
                                source_in="1/2",
                                span=FrameRange(start=48, end=72),
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    all_cuts = _edit(
        project,
        tmp_path,
        component="dissolve.motion",
        instance="all",
        selection={"sequence": "main", "tracks": ["V1"]},
    )
    assert all_cuts.instance.metadata["cut_count"] == 2
    assert all_cuts.instance.metadata["cut_frames"] == [24, 48]
    assert all_cuts.instance.metadata["transition_frames"] == 12
    assert _get(all_cuts.project, "sequences/main/tracks/V1/clips/b/transition")[
        "frames"
    ] == 6
    assert _get(all_cuts.project, "sequences/main/tracks/V1/clips/c/transition")[
        "frames"
    ] == 6

    only_c = _edit(
        project,
        tmp_path,
        component="dissolve.motion",
        instance="only-c",
        selection={"sequence": "main", "tracks": ["V1"], "clips": ["c"]},
    )
    assert only_c.instance.metadata["cut_frames"] == [48]
    assert only_c.project.sequence("main").tracks[0].clips[1].transition is None
    assert only_c.project.sequence("main").tracks[0].clips[2].transition is not None

    all_selected = _edit(
        project,
        tmp_path,
        component="dissolve.motion",
        instance="all-selected",
        selection={"sequence": "main", "clips": ["a", "b", "c"]},
    )
    assert all_selected.instance.metadata["cut_count"] == 2
    assert all_selected.instance.metadata["cut_frames"] == [24, 48]

    doc = project.model_dump(mode="json")
    doc["sequences"][0]["protected"] = [
        {
            "id": "lock",
            "span": {"start": 22, "end": 26},
            "label": "lock cut",
            "tracks": ["V1"],
        }
    ]
    protected = Project.model_validate(doc)
    blocked = _edit(
        protected,
        tmp_path,
        component="dissolve.motion",
        instance="blocked",
        selection={"sequence": "main", "tracks": ["V1"], "range": {"start": 0, "end": 36}},
    )
    assert blocked.proposal.operations == ()
    hint = next(hint for hint in blocked.proposal.hints if hint.kind == "fallback")
    assert hint.details["protected"] == "lock"

    single = Project(
        assets=[Asset(id="a", path="a.mov", duration=2, streams=["video"])],
        sequences=[
            Sequence(
                id="main",
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="only", asset="a", span=FrameRange(start=0, end=12))
                        ],
                    )
                ],
            )
        ],
    )
    none = _edit(single, tmp_path, component="dissolve.motion", instance="none")
    assert none.instance.metadata["cut_count"] == 0
    assert none.proposal.operations == ()
    assert any(hint.kind == "fallback" for hint in none.proposal.hints)
    with pytest.raises(ValueError, match="no adjacent cut"):
        _edit(
            single,
            tmp_path,
            component="dissolve.motion",
            selection={"sequence": "main", "clips": ["only"]},
        )


# ---------------------------------------------------------------------------
# motion.ramp
# ---------------------------------------------------------------------------


def _ramp_source_integral(seq: Sequence, clip_ids) -> Fraction:
    total = Fraction(0)
    clips = {clip.id: clip for clip in seq.tracks[0].clips}
    for clip_id in clip_ids:
        clip = clips[clip_id]
        end_rate = clip.end_rate if clip.end_rate is not None else clip.rate
        total += clip.span.length * (clip.rate + end_rate) / (2 * seq.fps)
    return total


def test_motion_ramp_example_integrates_source_and_deletes_cleanly(tmp_path):
    data, project = _load_example("motion/ramp/examples/promo.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["beat_frames"] == [12, 24, 36]
    assert metadata["beats_missing"] is False
    assert metadata["segment_count"] == 4
    assert metadata["output_frames"] == 55
    assert metadata["segment_ids"][0] == "shot"
    assert metadata["segment_ids"][1:] == ["shot.ramp.1", "shot.ramp.2", "shot.ramp.3"]
    assert metadata["audio_pitch_preserving"] is True
    assert metadata["sources"] == ["b1", "b2", "b3"]
    assert plan.proposal.operations[0].op == "retime_segments"
    assert isinstance(plan.proposal.operations[0], RetimeSegments)
    seq = plan.project.sequence("main")
    assert seq.duration_frames == 55
    # The emitted linear-rate segments integrate exactly to the source extent.
    assert _ramp_source_integral(seq, metadata["segment_ids"]) == Fraction(2)
    clips = seq.tracks[0].clips
    assert clips[0].id == "shot" and clips[0].span.start == 0
    assert clips[-1].span.end == 55
    assert len(clips) == metadata["segment_count"]
    assert all(
        left.span.end == right.span.start
        for left, right in zip(clips, clips[1:], strict=False)
    )
    assert any(clip.end_rate is not None for clip in clips)
    # Ownership delete restores the original single clip and removes siblings.
    deleted = _edit(plan.project, tmp_path, instance="ramp-shot", action="delete")
    restored = deleted.project.sequence("main").tracks[0].clips
    assert [clip.id for clip in restored] == ["shot"]
    assert restored[0].span == FrameRange(start=0, end=48)
    assert restored[0].source_in == 0
    assert restored[0].rate == 1 and restored[0].end_rate is None
    assert deleted.project.components == ()
    assert len(deleted.report["removed_objects"]) == 3


def test_motion_ramp_update_manual_override_and_reset(tmp_path):
    data, project = _load_example("motion/ramp/examples/promo.json")
    plan = _apply(data, project, tmp_path)
    updated = _edit(
        plan.project,
        tmp_path,
        instance="ramp-shot",
        action="update",
        params={"rates": [1.0, 1.0, 1.0]},
    )
    seq = updated.project.sequence("main")
    assert updated.instance.metadata["output_frames"] == 48
    assert seq.duration_frames == 48
    assert _ramp_source_integral(seq, updated.instance.metadata["segment_ids"]) == Fraction(2)
    clips = seq.tracks[0].clips
    assert len(clips) == 4
    assert {clip.id for clip in clips} == {"shot", "shot.ramp.1", "shot.ramp.2", "shot.ramp.3"}
    assert all(clip.rate == 1 and clip.end_rate is None for clip in clips)
    assert [clip.span.start for clip in clips] == [0, 12, 24, 36]
    # A manual retime field is retained on reapply and reset on request.
    path = "sequences/main/tracks/V1/clips/shot/rate"
    manual = _manual(updated.project, path, "2")
    overridden = _edit(manual, tmp_path, instance="ramp-shot", action="reapply")
    assert overridden.report["overrides"][0]["path"] == path
    assert overridden.report["overrides"][0]["restored"] is True
    assert _get(overridden.project, path) == "2"
    reset = _edit(
        overridden.project,
        tmp_path,
        instance="ramp-shot",
        action="reset",
        reset=(path,),
    )
    assert reset.report["reset"] == [path]
    assert _get(reset.project, path) == "1"
    detached = _edit(reset.project, tmp_path, instance="ramp-shot", action="detach")
    assert detached.project.components == ()
    assert _get(detached.project, path) == "1"


def _ripple_project():
    return Project(
        assets=[
            Asset(id="action", path="action.mov", duration=4, streams=["video", "audio"]),
            Asset(id="other", path="other.mov", duration=2, streams=["video", "audio"]),
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="shot",
                                asset="action",
                                span=FrameRange(start=0, end=24),
                            ),
                            Clip(
                                id="following",
                                asset="other",
                                span=FrameRange(start=24, end=36),
                            ),
                        ],
                    )
                ],
            )
        ],
    )


def test_motion_ramp_missing_beats_fallback_ripple_fit_and_validation(tmp_path):
    project = _ripple_project()
    plan = _edit(
        project,
        tmp_path,
        component="motion.ramp",
        instance="ramp-follow",
        selection={"sequence": "main", "tracks": ["V1"], "clips": ["shot"]},
        params={"mode": "output_length", "target_frames": 36, "edge_rate": 1.0},
    )
    metadata = plan.instance.metadata
    assert metadata["beats_missing"] is True
    assert metadata["sources"] == []
    assert metadata["output_frames"] == 36
    assert any(
        hint.kind == "fallback" and hint.fallback and "beat observations" in hint.reason
        for hint in plan.proposal.hints
    )
    assert [(task.asset, task.provider, task.stream) for task in plan.proposal.tasks] == [
        ("action", "beat-grid", "audio")
    ]
    clips = {clip.id: clip for clip in plan.project.sequence("main").tracks[0].clips}
    assert clips["shot"].span == FrameRange(start=0, end=18)
    assert clips["following"].span == FrameRange(start=36, end=48)
    # Delete restores both the original shot and the shifted following clip.
    deleted = _edit(plan.project, tmp_path, instance="ramp-follow", action="delete")
    restored = {
        clip.id: clip
        for clip in deleted.project.sequence("main").tracks[0].clips
    }
    assert set(restored) == {"shot", "following"}
    assert restored["shot"].span == FrameRange(start=0, end=24)
    assert restored["following"].span == FrameRange(start=24, end=36)

    # Disabling ripple rejects an output that would overlap the next clip.
    with pytest.raises(ValueError, match="overlap the next clip"):
        _edit(
            project,
            tmp_path,
            component="motion.ramp",
            instance="no-ripple",
            selection={"sequence": "main", "tracks": ["V1"], "clips": ["shot"]},
            params={
                "mode": "output_length",
                "target_frames": 48,
                "ripple": False,
            },
        )

    # A source-extent request longer than available media is clamped and reported.
    promo_data, promo_project = _load_example("motion/ramp/examples/promo.json")
    fit = _edit(
        promo_project,
        tmp_path,
        component="motion.ramp",
        instance="fit",
        selection=promo_data["request"]["selection"],
        params={
            "mode": "output_length",
            "target_frames": 120,
            "edge_rate": 1.0,
            "rates": [4.0],
        },
    )
    assert fit.instance.metadata["output_frames"] == 120
    assert fit.instance.metadata["source_extent_seconds"] == "6"
    assert any(
        hint.kind == "fallback" and hint.fallback and "available source extent" in hint.reason
        for hint in fit.proposal.hints
    )

    # Beat indices select knots and explicitly supplied rates must match.
    data, promo = _load_example("motion/ramp/examples/promo.json")
    subset = _edit(
        promo,
        tmp_path,
        component="motion.ramp",
        instance="subset",
        selection=data["request"]["selection"],
        params={"beat_indices": [0, 2], "rates": [1.0, 0.5]},
        preset="source-extent",
    )
    assert subset.instance.metadata["beat_frames"] == [12, 36]
    with pytest.raises(ValueError, match="out of range"):
        _edit(
            promo,
            tmp_path,
            component="motion.ramp",
            selection=data["request"]["selection"],
            params={"beat_indices": [3]},
        )
    with pytest.raises(ValueError, match="rates must match beat_indices length"):
        _edit(
            promo,
            tmp_path,
            component="motion.ramp",
            selection=data["request"]["selection"],
            params={"beat_indices": [0, 2], "rates": [1.0]},
        )
    with pytest.raises(ValueError, match="speech_seconds"):
        _edit(
            promo,
            tmp_path,
            component="motion.ramp",
            selection=data["request"]["selection"],
            speech_seconds=(("0", "1"),),
        )


# ---------------------------------------------------------------------------
# color.match
# ---------------------------------------------------------------------------


def test_color_match_example_corrections_and_ownership_flows(tmp_path):
    data, project = _load_example("color/match/examples/solids.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    correction = metadata["corrections"][0]
    assert correction["clip"] == "target-clip"
    assert correction["exposure_stops"] == pytest.approx(0.617399, abs=1e-5)
    assert correction["gain"][0] == pytest.approx(0.905341, abs=1e-5)
    assert correction["gain"][1] == pytest.approx(1.047607, abs=1e-5)
    assert correction["gain"][2] == pytest.approx(1.086407, abs=1e-5)
    assert correction["saturation"] == pytest.approx(0.99999, abs=1e-4)
    assert metadata["reference"]["clip"] == "ref-clip"
    assert metadata["reference"]["input_transform"]["kind"] == "solid"
    assert metadata["input_transform_space"] == "sRGB display-encoded 8-bit full range"
    assert metadata["stages"]["exposure"] == {"enabled": True, "strength": 1.0}
    target_grade = plan.project.sequence("main").tracks[0].clips[1].picture.grade
    assert target_grade.exposure == correction["exposure_stops"]
    assert list(target_grade.gain) == correction["gain"]
    assert target_grade.saturation == correction["saturation"]
    ref_grade = plan.project.sequence("main").tracks[0].clips[0].picture.grade
    assert ref_grade.exposure == 0 and ref_grade.saturation == 1
    assert plan.proposal.operations[0].op == "picture"
    assert Project.model_validate_json(plan.project.model_dump_json()) == plan.project

    exposure_path = "sequences/main/tracks/V1/clips/target-clip/picture/grade/exposure"
    gain_path = "sequences/main/tracks/V1/clips/target-clip/picture/grade/gain"
    sat_path = "sequences/main/tracks/V1/clips/target-clip/picture/grade/saturation"
    # Manual exposure change survives updates and reapplies.
    manual = _manual(plan.project, exposure_path, 0.25)
    overridden = _edit(manual, tmp_path, instance="camera-match", action="reapply")
    assert overridden.report["overrides"][0]["path"] == exposure_path
    assert overridden.report["overrides"][0]["current"] == 0.25
    assert overridden.report["overrides"][0]["retained"] == pytest.approx(
        0.617399, abs=1e-5
    )
    assert overridden.report["overrides"][0]["restored"] is True
    assert _get(overridden.project, exposure_path) == 0.25
    updated = _edit(
        manual,
        tmp_path,
        instance="camera-match",
        action="update",
        params={"exposure_strength": 0.5},
    )
    assert _get(updated.project, exposure_path) == 0.25
    assert updated.instance.params["exposure_strength"] == 0.5
    reset = _edit(
        updated.project,
        tmp_path,
        instance="camera-match",
        action="reset",
        reset=(exposure_path,),
    )
    assert reset.report["reset"] == [exposure_path]
    assert _get(reset.project, exposure_path) == pytest.approx(0.617399 * 0.5, abs=1e-5)

    # Switching to exposure-only restores neutral balance and saturation.
    exposure_only = _edit(
        plan.project,
        tmp_path,
        instance="camera-match",
        action="update",
        preset="exposure-only",
    )
    assert _get(exposure_only.project, gain_path) == [1, 1, 1]
    assert _get(exposure_only.project, sat_path) == 1
    assert _get(exposure_only.project, exposure_path) == pytest.approx(
        0.617399, abs=1e-5
    )
    assert {field.path for field in exposure_only.instance.fields} == {exposure_path}
    assert exposure_only.instance.metadata["stages"]["balance"]["enabled"] is False
    # Delete restores the original grade stages.
    deleted = _edit(plan.project, tmp_path, instance="camera-match", action="delete")
    grade = deleted.project.sequence("main").tracks[0].clips[1].picture.grade
    assert (grade.exposure, tuple(grade.gain), grade.saturation) == (0, (1, 1, 1), 1)
    preserved = _edit(manual, tmp_path, instance="camera-match", action="delete")
    preserved_grade = preserved.project.sequence("main").tracks[0].clips[1].picture.grade
    assert preserved_grade.exposure == 0.25
    assert any(item.get("reason") == "modified" for item in preserved.report["preserved"])
    detached = _edit(plan.project, tmp_path, instance="camera-match", action="detach")
    assert detached.project.components == ()
    assert _get(detached.project, exposure_path) == pytest.approx(0.617399, abs=1e-5)


def test_color_match_multi_target_region_reference_range_and_clamps(tmp_path):
    data, project = _load_example("color/match/examples/solids.json")
    doc = project.model_dump(mode="json")
    doc["assets"].append({"id": "third-solid", "kind": "solid", "solid": "#605070"})
    doc["sequences"][0]["tracks"][0]["clips"].append(
        {
            "id": "third-clip",
            "asset": "third-solid",
            "span": {"start": 24, "end": 36},
        }
    )
    multi = Project.model_validate(doc)
    plan = _edit(
        multi,
        tmp_path,
        component="color.match",
        instance="multi",
        selection={"sequence": "main"},
        inputs={
            "reference_range": {"start": 0, "end": 6},
            "region": [0.0, 0.0, 0.5, 0.5],
        },
        params={"sample_frames": 1},
    )
    metadata = plan.instance.metadata
    assert metadata["target_count"] == 2
    assert metadata["reference_clip"] == "ref-clip"
    assert metadata["reference"]["temporal_range"] == {"start": 0, "end": 6}
    assert metadata["reference"]["region"] == [0.0, 0.0, 0.5, 0.5]
    assert [item["clip"] for item in metadata["corrections"]] == [
        "target-clip",
        "third-clip",
    ]
    assert len(plan.instance.fields) == 6
    for clip_id in ("target-clip", "third-clip"):
        grade = _get(
            plan.project,
            f"sequences/main/tracks/V1/clips/{clip_id}/picture/grade/exposure",
        )
        assert grade != 0
    deleted = _edit(plan.project, tmp_path, instance="multi", action="delete")
    for clip_id in ("target-clip", "third-clip"):
        assert (
            _get(
                deleted.project,
                f"sequences/main/tracks/V1/clips/{clip_id}/picture/grade/exposure",
            )
            == 0
        )

    clamped = _edit(
        project,
        tmp_path,
        component="color.match",
        instance="clamped",
        selection=data["request"]["selection"],
        params={"sample_frames": 1, "max_exposure_stops": 0.1},
    )
    assert clamped.instance.metadata["clamped"]
    assert clamped.instance.metadata["clamped"][0]["stage"] == "exposure"
    assert clamped.instance.metadata["corrections"][0]["exposure_stops"] == 0.1
    assert any(hint.kind == "review" for hint in clamped.proposal.hints)

    with pytest.raises(ValueError, match="stay within the frame"):
        _edit(
            project,
            tmp_path,
            component="color.match",
            selection=data["request"]["selection"],
            inputs={"region": [0.8, 0.0, 0.5, 0.5]},
            params={"sample_frames": 1},
        )
    with pytest.raises(ValueError, match="requires a reference and at least one target"):
        single = Project(
            assets=project.assets,
            sequences=[
                Sequence(
                    id="main",
                    fps=24,
                    width=64,
                    height=48,
                    tracks=[
                        Track(
                            id="V1",
                            kind="video",
                            clips=[
                                Clip(
                                    id="ref-clip",
                                    asset="ref-solid",
                                    span=FrameRange(start=0, end=12),
                                )
                            ],
                        )
                    ],
                )
            ],
        )
        _edit(single, tmp_path, component="color.match", instance="missing")


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_color_match_decodes_media_sources_and_records_transform(tmp_path):
    from openscissors.edit import AddTrack, Place, Register, apply
    from openscissors.media import probe

    def ffmpeg(*args):
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
        )

    paths = {}
    for name, color in (("ref", "0xD0C0A0"), ("target", "0x9090C0")):
        path = tmp_path / f"{name}.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=64x48:r=24:d=1",
            "-c:v",
            "ffv1",
            path,
        )
        paths[name] = path
    project = apply(
        Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)]),
        Register(asset=probe("ref", paths["ref"])),
        Register(asset=probe("target", paths["target"])),
        AddTrack(track="V1", kind="video"),
        Place(
            track="V1",
            clip={"id": "ref-clip", "asset": "ref", "span": {"start": 0, "end": 12}},
        ),
        Place(
            track="V1",
            clip={"id": "target-clip", "asset": "target", "span": {"start": 12, "end": 24}},
        ),
    )
    plan = _edit(
        project,
        tmp_path,
        component="color.match",
        instance="media-match",
        selection={
            "sequence": "main",
            "roles": {"reference": "ref-clip", "target": "target-clip"},
        },
        params={"sample_frames": 1},
    )
    metadata = plan.instance.metadata
    transform = metadata["targets"][0]["input_transform"]
    assert transform["kind"] == "media"
    assert (transform["width"], transform["height"], transform["rotation"]) == (64, 48, 0)
    assert transform["space"] == "sRGB display-encoded 8-bit full range"
    correction = metadata["corrections"][0]
    assert correction["exposure_stops"] > 0
    assert _get(
        plan.project,
        "sequences/main/tracks/V1/clips/target-clip/picture/grade/exposure",
    ) == correction["exposure_stops"]


# ---------------------------------------------------------------------------
# captions.bilingual
# ---------------------------------------------------------------------------


def test_captions_bilingual_example_links_words_and_owns_cues_and_styles(tmp_path):
    data, project = _load_example("captions/bilingual/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["cue_ids"] == [
        "bilingual-w1.primary",
        "bilingual-w1.secondary",
        "bilingual-w5.primary",
        "bilingual-w5.secondary",
    ]
    assert metadata["style_names"] == ["BilingualPrimary", "BilingualSecondary"]
    assert metadata["phrases"] == 2
    assert metadata["protected_terms"] == ["NASA team"]
    assert metadata["missing_translations"] == []
    assert metadata["fallback"] is None or metadata["fallback"]["stage"] == "family_missing"
    seq = plan.project.sequence("main")
    assert [style.name for style in seq.styles] == [
        "Default",
        "BilingualPrimary",
        "BilingualSecondary",
    ]
    primary = next(style for style in seq.styles if style.name == "BilingualPrimary")
    secondary = next(style for style in seq.styles if style.name == "BilingualSecondary")
    assert primary.color == "#FFFFFF" and primary.size == 52 and primary.margin == 108
    assert secondary.color == "#FFE082" and secondary.size == 38 and secondary.margin == 48
    cues = {cue.id: cue for cue in seq.cues}
    assert cues["bilingual-w1.primary"].text == "The new NASA team."
    assert cues["bilingual-w1.primary"].span == FrameRange(start=0, end=24)
    assert cues["bilingual-w1.secondary"].text == "NASA 新团队。"
    assert cues["bilingual-w5.primary"].text == "Dr. Li added 3 kg."
    assert len(cues["bilingual-w5.primary"].source_words) == 5
    assert cues["bilingual-w5.primary"].source_words[0].text == "Dr."
    assert all(len(cue.source_words) for cue in cues.values())
    assert sum(len(cue.source_words) for cue in cues.values()) == metadata["word_links"]
    assert all(
        item["reading"]["chars_per_second"] > 0 for item in metadata["cues"]
    )
    assert all(item["occupied_region"]["width"] > 0 for item in metadata["cues"])
    assert any(
        hint.kind == "inspect" and hint.range is not None
        for hint in plan.proposal.hints
    )
    assert Project.model_validate_json(plan.project.model_dump_json()) == plan.project

    cue_path = "sequences/main/cues/bilingual-w1.primary/text"
    manual = _manual(plan.project, cue_path, "The new NASA team!")
    reapply = _edit(manual, tmp_path, instance="bilingual-host", action="reapply")
    assert reapply.report["overrides"][0]["path"] == cue_path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, cue_path) == "The new NASA team!"
    reset = _edit(
        reapply.project,
        tmp_path,
        instance="bilingual-host",
        action="reset",
        reset=(cue_path,),
    )
    assert reset.report["reset"] == [cue_path]
    assert _get(reset.project, cue_path) == "The new NASA team."
    detached = _edit(plan.project, tmp_path, instance="bilingual-host", action="detach")
    assert detached.project.components == ()
    assert len(detached.project.sequence("main").cues) == 4

    deleted = _edit(plan.project, tmp_path, instance="bilingual-host", action="delete")
    assert deleted.project.sequence("main").cues == ()
    assert [style.name for style in deleted.project.sequence("main").styles] == ["Default"]
    assert len(deleted.report["removed_objects"]) == 6
    assert not deleted.report["preserved"]

    preserved = _edit(manual, tmp_path, instance="bilingual-host", action="delete")
    seq = preserved.project.sequence("main")
    assert [cue.id for cue in seq.cues] == ["bilingual-w1.primary"]
    assert seq.cues[0].text == "The new NASA team!"
    assert [style.name for style in seq.styles] == ["Default", "BilingualPrimary"]
    reasons = {item.get("reason") for item in preserved.report["preserved"]}
    assert {"modified", "referenced"}.issubset(reasons)


def test_captions_bilingual_tokens_precedence_studio_aliases_and_overrides(tmp_path):
    data, project = _load_example("captions/bilingual/examples/interview.json")
    (tmp_path / "STUDIO.md").write_text(
        '---\nbrand:\n  primary: "#112233"\n  secondary: "#445566"\n---\n',
        encoding="utf8",
    )
    studio = _apply(data, project, tmp_path)
    assert studio.report["tokens"]["caption.primary_color"] == "#112233"
    assert studio.report["tokens"]["caption.secondary_color"] == "#445566"
    styles = {style.name: style for style in studio.project.sequence("main").styles}
    assert styles["BilingualPrimary"].color == "#112233"
    assert styles["BilingualSecondary"].color == "#445566"

    overridden = _apply(
        data,
        project,
        tmp_path,
        params=None,
        inputs=data["request"]["inputs"],
    )
    # Apply again with explicit instance token overrides through a second registry root
    # so the override layer wins over both STUDIO.md and built-ins.
    doc = overridden.project.model_dump(mode="json")
    doc["components"] = []
    doc["sequences"][0]["cues"] = []
    doc["sequences"][0]["styles"] = [
        style for style in doc["sequences"][0]["styles"] if style["name"] == "Default"
    ]
    clean = Project.model_validate(doc)
    edit = ComponentEdit(
        op="component",
        component="captions.bilingual",
        instance="branded",
        preset="default",
        selection=data["request"]["selection"],
        inputs=data["request"]["inputs"],
        tokens={"caption.primary_color": "#0000FF", "brand.secondary": "#010203"},
    )
    branded = plan_component(clean, tmp_path, edit)
    assert branded.report["tokens"]["caption.primary_color"] == "#0000FF"
    assert branded.report["tokens"]["caption.secondary_color"] == "#010203"
    assert branded.instance.token_overrides == {
        "caption.primary_color": "#0000FF",
        "brand.secondary": "#010203",
    }
    styles = {style.name: style for style in branded.project.sequence("main").styles}
    assert styles["BilingualPrimary"].color == "#0000FF"
    assert styles["BilingualSecondary"].color == "#010203"
    # Token-only updates keep stored overrides and resolve them again.
    updated = _edit(
        branded.project,
        tmp_path,
        instance="branded",
        action="update",
        tokens={"type.caption_font": "DejaVu Sans"},
    )
    assert updated.instance.token_overrides["caption.primary_color"] == "#0000FF"
    assert updated.report["tokens"]["caption.primary_font"] == "DejaVu Sans"


def test_captions_bilingual_missing_translations_speech_fallback_and_no_observations(tmp_path):
    data, project = _load_example("captions/bilingual/examples/interview.json")
    partial = _apply(
        data,
        project,
        tmp_path,
        inputs={
            "translations": {"The new NASA team.": "NASA 新团队。"},
            "protected_terms": ["NASA team"],
        },
    )
    metadata = partial.instance.metadata
    assert metadata["cue_count"] == 3
    assert metadata["style_count"] == 2
    assert len(metadata["missing_translations"]) == 1
    assert metadata["missing_translations"][0]["text"] == "Dr. Li added 3 kg."
    assert any(
        hint.kind == "fallback" and hint.fallback and "translations are missing" in hint.reason
        for hint in partial.proposal.hints
    )

    doc = project.model_dump(mode="json")
    doc["observations"] = [
        {
            "id": "s1",
            "kind": "speech",
            "asset": "cam",
            "start": "0",
            "end": "2",
            "text": "Spoken phrase",
            "speaker": "Host",
        }
    ]
    speech_project = Project.model_validate(doc)
    speech = _apply(data, speech_project, tmp_path)
    assert speech.instance.metadata["fallback"] == "speech_regions"
    assert speech.instance.metadata["cue_count"] == 1
    assert speech.instance.metadata["style_count"] == 1
    assert speech.instance.metadata["word_links"] == 0
    assert any(
        hint.kind == "fallback" and hint.fallback and "word observations" in hint.reason
        for hint in speech.proposal.hints
    )
    tasks = [(task.asset, task.provider, task.stream) for task in speech.proposal.tasks]
    assert tasks == [("cam", "word-timestamps", "audio")]

    doc["observations"] = []
    empty = _apply(data, Project.model_validate(doc), tmp_path)
    assert empty.proposal.operations == ()
    assert empty.project.sequence("main").cues == ()
    assert empty.instance.metadata["fallback"] == "no_observations"
    assert empty.instance.metadata["missing_observations"] is True
    assert any(hint.kind == "fallback" for hint in empty.proposal.hints)
    assert empty.proposal.tasks[0].provider == "word-timestamps"
    deleted = _edit(empty.project, tmp_path, instance="bilingual-host", action="delete")
    assert deleted.project.components == ()


def test_captions_bilingual_style_name_collision_and_bad_tokens(tmp_path):
    data, project = _load_example("captions/bilingual/examples/interview.json")
    doc = project.model_dump(mode="json")
    doc["sequences"][0]["styles"].append({"name": "Custom", "font": "DejaVu Sans"})
    collision = Project.model_validate(doc)
    with pytest.raises(ValueError, match="already exists"):
        _edit(
            collision,
            tmp_path,
            component="captions.bilingual",
            instance="collision",
            selection=data["request"]["selection"],
            inputs=data["request"]["inputs"],
            params={"primary_style": "Custom"},
        )
    with pytest.raises(ValueError, match="must differ"):
        _edit(
            project,
            tmp_path,
            component="captions.bilingual",
            selection=data["request"]["selection"],
            params={"primary_style": "Same", "secondary_style": "Same"},
        )
    with pytest.raises(ValueError, match="Invalid caption style|Invalid parameter"):
        _edit(
            project,
            tmp_path,
            component="captions.bilingual",
            selection=data["request"]["selection"],
            tokens={"caption.primary_color": "not-a-color"},
        )


def _write_test_font(path, chars, family):
    order = [".notdef"]
    glyphs = {".notdef": TTGlyphPen(None).glyph()}
    cmap = {}
    for char in dict.fromkeys(chars):
        name = f"uni{ord(char):04X}"
        pen = TTGlyphPen(None)
        pen.moveTo((0, 0))
        pen.lineTo((0, 500))
        pen.lineTo((400, 500))
        pen.lineTo((400, 0))
        pen.closePath()
        glyphs[name] = pen.glyph()
        order.append(name)
        cmap[ord(char)] = name
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(cmap)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({glyph: (500, 0) for glyph in order})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": family, "styleName": "Regular"})
    builder.setupOS2()
    builder.setupPost()
    builder.save(str(path))


def test_captions_bilingual_resolve_fonts_without_fontconfig(tmp_path, monkeypatch):
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    ascii_chars = "".join(chr(code) for code in range(32, 127))
    cjk_chars = "新团队。李博士增加了公斤" + ascii_chars
    _write_test_font(fonts / "test-sans.ttf", ascii_chars, "Test Sans")
    _write_test_font(fonts / "test-cjk.ttf", cjk_chars, "Test CJK")
    data, project = _load_example("captions/bilingual/examples/interview.json")
    request = data["request"]
    edit = ComponentEdit(
        op="component",
        component=request["component"],
        instance=request["instance"],
        preset=request["preset"],
        selection=request["selection"],
        inputs=request["inputs"],
        tokens={
            "caption.primary_font": "Test Sans",
            "caption.secondary_font": "Test Sans",
        },
    )
    builder = Registry(tmp_path).load_builder("captions.bilingual")
    namespace = builder.__globals__
    monkeypatch.setitem(namespace, "_font_search_dirs", lambda: (fonts,))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    for name in ("_directory_entries", "_fc_match", "_fc_entries"):
        namespace[name].cache_clear()
    try:
        plan = plan_component(project, tmp_path, edit)
    finally:
        for name in ("_directory_entries", "_fc_match", "_fc_entries"):
            namespace[name].cache_clear()
    metadata = plan.instance.metadata
    assert metadata["fallback"] is None
    assert metadata["font_fallbacks"]
    secondary = metadata["font_fallbacks"][0]
    assert secondary["role"] == "secondary"
    assert secondary["requested_font"] == "Test Sans"
    assert secondary["coverage_fallback"]["selected_family"] == "Test CJK"


# ---------------------------------------------------------------------------
# Package completeness and preset schema checks
# ---------------------------------------------------------------------------


def test_bundled_reference_packages_are_complete_and_presets_validate():
    registry = Registry()
    manifests = registry.manifests()
    assert {
        "audio.duck",
        "captions.bilingual",
        "color.match",
        "dialogue.tighten",
        "dissolve.motion",
        "motion.ramp",
    } <= {manifest.id for manifest in manifests}
    for manifest in manifests:
        entry = registry.entry(manifest.id)
        assert entry.source == "bundled"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.version == "1.0.0"
        assert manifest.presets
        assert manifest.cost.get("class") == "local"
        assert registry.skill(manifest.id).startswith(f"# {manifest.id}")
        examples = registry.examples(manifest.id)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == manifest.id
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
        schema = registry.describe(manifest.id, ["schema"])
        assert "properties" in schema["schema"]
        params_class = registry.load_params_class(manifest.id)
        for preset_name in manifest.presets:
            raw = registry.raw_preset_data(manifest.id, preset_name)
            assert raw["version"] == 1
            assert raw["description"]
            params_class.model_validate(raw["params"])
            data = registry.load_preset_data(manifest.id, preset_name)
            assert data["params"]


def test_reference_examples_apply_and_roundtrip_with_declared_expectations(tmp_path):
    for relative in (
        "audio/duck/examples/interview.json",
        "captions/bilingual/examples/interview.json",
        "color/match/examples/solids.json",
        "dialogue/tighten/examples/interview.json",
        "dissolve/motion/examples/interview.json",
        "motion/ramp/examples/promo.json",
    ):
        data, project = _load_example(relative)
        plan = _apply(data, project, tmp_path)
        _assert_expected(data, plan)
        assert Project.model_validate_json(plan.project.model_dump_json()) == plan.project
        assert plan.project.revision == 0
        assert len([item for item in plan.project.components if item.id == plan.instance.id]) == 1
