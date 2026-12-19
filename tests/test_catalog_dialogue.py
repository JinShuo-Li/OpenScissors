import json
import math
import shutil
import struct
import wave

import pytest

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit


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
    return plan_component(project, root, ComponentEdit(op="component", component=component, **kwargs))


def _get(project, path):
    exists, value = get_path_doc(project.model_dump(mode="json"), path)
    assert exists, path
    return value


def _manual(project, path, value):
    doc = project.model_dump(mode="json")
    set_path_doc(doc, path, value)
    return Project.model_validate(doc)


def _track(sequence, track_id):
    return next(track for track in sequence.tracks if track.id == track_id)


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def test_dialogue_family_packages_are_complete_and_presets_validate():
    ids = {
        "dialogue.pause_compress",
        "dialogue.alternate_take",
        "dialogue.j_cut",
        "dialogue.l_cut",
        "dialogue.room_tone_bridge",
    }
    registry = Registry()
    for component in ids:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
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


def test_pause_compress_example_metadata_and_duration(tmp_path):
    data, project = _example("dialogue/pause_compress/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    assert plan.instance.metadata["removed_spans"] == [{"start": 33, "end": 57}]
    assert plan.proposal.operations[0].op == "range"
    assert plan.proposal.operations[0].mode == "extract"
    for track in plan.project.sequence("main").tracks:
        assert sum(clip.span.length for clip in track.clips) == 156
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())
    assert plan.report["instance"]["metadata"]["compressed"] == 1


def test_pause_compress_fallback_marker_and_protection(tmp_path):
    data, project = _example("dialogue/pause_compress/examples/interview.json")
    doc = project.model_dump(mode="json")
    doc["observations"] = []
    plan = _apply(data, Project.model_validate(doc), tmp_path)
    assert plan.proposal.operations == ()
    assert plan.instance.metadata["fallback"] is True
    assert plan.instance.metadata["compressed"] == 0
    assert plan.proposal.tasks and plan.proposal.tasks[0].provider == "vad"
    assert any(hint.fallback for hint in plan.proposal.hints)

    marked_doc = project.model_dump(mode="json")
    marked_doc["sequences"][0]["markers"] = [{"id": "m", "at": 45, "text": "hold"}]
    marked = _apply(data, Project.model_validate(marked_doc), tmp_path)
    assert marked.proposal.operations == ()
    assert marked.instance.metadata["skipped_by_reason"] == {"marker": 1}

    protected_doc = project.model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "p", "span": {"start": 40, "end": 50}, "tracks": ["V1", "A1"]}
    ]
    protected = _apply(data, Project.model_validate(protected_doc), tmp_path)
    assert protected.proposal.operations == ()
    assert protected.instance.metadata["skipped_by_reason"] == {"protected": 1}


def test_alternate_take_replace_restore_override_and_errors(tmp_path):
    data, project = _example("dialogue/alternate_take/examples/single_take.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    clip = plan.project.sequence("main").tracks[0].clips[0]
    assert clip.asset == "take2"
    assert plan.proposal.operations[0].op == "replace"
    assert plan.proposal.operations[0].asset == "take2"

    override_path = "sequences/main/tracks/V1/clips/shot/asset"
    manual = _manual(plan.project, override_path, "cam")
    reapply = _edit(manual, tmp_path, "dialogue.alternate_take", instance="take-main", action="reapply")
    assert reapply.report["overrides"][0]["path"] == override_path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, override_path) == "cam"

    reset = _edit(
        reapply.project,
        tmp_path,
        "dialogue.alternate_take",
        instance="take-main",
        action="reset",
        reset=(override_path,),
    )
    assert _get(reset.project, override_path) == "take2"

    updated = _edit(
        plan.project,
        tmp_path,
        "dialogue.alternate_take",
        instance="take-main",
        action="update",
        params={"offset_ms": 100},
    )
    assert updated.instance.metadata["offset_ms"] == 100
    assert _get(updated.project, "sequences/main/tracks/V1/clips/shot/source_in") != "0"

    deleted = _edit(plan.project, tmp_path, "dialogue.alternate_take", instance="take-main", action="delete")
    assert deleted.project.sequence("main").tracks[0].clips[0].asset == "cam"
    assert deleted.project.components == ()

    with pytest.raises(ValueError, match="before zero"):
        _apply(data, project, tmp_path, params={"offset_ms": -100})
    with pytest.raises(ValueError, match="must not be empty"):
        _apply(data, project, tmp_path, inputs={"takes": []})
    short_doc = project.model_dump(mode="json")
    short_doc["assets"][1]["duration"] = 1
    with pytest.raises(ValueError, match="shorter than the slot"):
        _apply(data, Project.model_validate(short_doc), tmp_path)


def test_j_cut_example_restore_update_and_short_handles(tmp_path):
    data, project = _example("dialogue/j_cut/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    track = _track(plan.project.sequence("main"), "A1")
    assert [(clip.id, clip.span.start, clip.span.end) for clip in track.clips] == [
        ("a1", 0, 16),
        ("a2", 16, 48),
    ]
    assert _track(plan.project.sequence("main"), "V1").clips[1].span.start == 24
    assert str(track.clips[1].source_in) == "1/6"
    assert plan.project.model_dump(mode="json")["sequences"][0]["tracks"][0]["clips"][0]["span"]["end"] == 24

    updated = _edit(
        plan.project, tmp_path, "dialogue.j_cut", instance="jcut-main", action="update", params={"frames": 4}
    )
    assert updated.instance.metadata["applied_frames"] == [4]
    assert _track(updated.project.sequence("main"), "A1").clips[0].span.end == 20
    deleted = _edit(plan.project, tmp_path, "dialogue.j_cut", instance="jcut-main", action="delete")
    original = _track(deleted.project.sequence("main"), "A1").clips
    assert [(clip.span.start, clip.span.end) for clip in original] == [(0, 24), (24, 48)]
    assert str(original[1].source_in) == "1/2"

    no_handle_doc = project.model_dump(mode="json")
    no_handle_doc["sequences"][0]["tracks"][1]["clips"][1]["source_in"] = "0"
    no_handle = Project.model_validate(no_handle_doc)
    closed = _apply(data, no_handle, tmp_path, params={"allow_shorter": False})
    assert closed.proposal.operations == ()
    assert closed.instance.metadata["applied_count"] == 0
    hint = next(hint for hint in closed.proposal.hints if hint.kind == "fallback")
    assert "frames=1" in hint.reason or "no usable pre-roll" in hint.reason


def test_l_cut_example_restore_and_protected_skip(tmp_path):
    data, project = _example("dialogue/l_cut/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    track = _track(plan.project.sequence("main"), "A1")
    assert [(clip.id, clip.span.start, clip.span.end) for clip in track.clips] == [
        ("a1", 0, 32),
        ("a2", 32, 48),
    ]
    assert _track(plan.project.sequence("main"), "V1").clips[1].span.start == 24
    deleted = _edit(plan.project, tmp_path, "dialogue.l_cut", instance="lcut-main", action="delete")
    restored = _track(deleted.project.sequence("main"), "A1").clips
    assert [(clip.span.start, clip.span.end) for clip in restored] == [(0, 24), (24, 48)]
    assert str(restored[1].source_in) == "1/2"

    protected_doc = project.model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "p", "span": {"start": 25, "end": 28}, "tracks": ["A1"]}
    ]
    protected = _apply(data, Project.model_validate(protected_doc), tmp_path)
    assert protected.proposal.operations == ()
    assert protected.instance.metadata["fallback"] is True
    assert any("protected range" in hint.reason for hint in protected.proposal.hints)

    short_doc = project.model_dump(mode="json")
    short_doc["sequences"][0]["tracks"][0]["clips"] = short_doc["sequences"][0]["tracks"][0]["clips"][:1]
    short = _apply(data, Project.model_validate(short_doc), tmp_path)
    assert short.proposal.operations == ()
    assert any("No adjacent video cuts" in hint.reason for hint in short.proposal.hints)


def test_room_tone_bridge_provided_gap_removal_and_protected_skip(tmp_path):
    data, project = _example("dialogue/room_tone_bridge/examples/gap.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["clip_ids"] == ["tone-main-tone-24"]
    clip = _track(plan.project.sequence("main"), "A1").clips[1]
    assert clip.id == "tone-main-tone-24"
    assert clip.asset == "tone" and clip.span == FrameRange(start=24, end=48)
    assert clip.mix.fade_in == 4 and clip.mix.fade_out == 4
    assert plan.proposal.operations[0].op == "place"

    deleted = _edit(
        plan.project, tmp_path, "dialogue.room_tone_bridge", instance="tone-main", action="delete"
    )
    assert [clip.id for clip in _track(deleted.project.sequence("main"), "A1").clips] == ["d1", "d2"]
    assert deleted.project.components == ()

    protected_doc = project.model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "p", "span": {"start": 30, "end": 35}, "tracks": ["A1"]}
    ]
    protected = _apply(data, Project.model_validate(protected_doc), tmp_path)
    assert protected.proposal.operations == ()
    assert protected.instance.metadata["skipped"] == 1
    assert protected.instance.metadata["gap_count"] == 0

    no_gap_doc = project.model_dump(mode="json")
    no_gap_doc["sequences"][0]["tracks"][0]["clips"][1]["span"] = {"start": 24, "end": 48}
    no_gap = _apply(data, Project.model_validate(no_gap_doc), tmp_path)
    assert no_gap.proposal.operations == ()
    assert any(hint.kind == "review" for hint in no_gap.proposal.hints)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required for source decoding")
def test_room_tone_bridge_selects_quiet_source_window(tmp_path):
    path = tmp_path / "talk.wav"
    rate = 16000
    frames = rate * 2
    samples = []
    for index in range(frames):
        # Loud tone in the first half, quiet room centre, another loud block.
        if rate // 2 <= index < rate:
            value = 0.002 * math.sin(2 * math.pi * 100 * index / rate)
        else:
            value = 0.4 * math.sin(2 * math.pi * 220 * index / rate)
        samples.append(int(value * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"".join(struct.pack("<h", item) for item in samples))
    asset = Asset(id="talk", path="talk.wav", duration=2, streams=["audio"])
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="A1",
                        kind="audio",
                        clips=[
                            Clip(id="d1", asset="talk", span=FrameRange(start=0, end=12)),
                            Clip(id="d2", asset="talk", span=FrameRange(start=24, end=36)),
                        ],
                    )
                ],
            )
        ],
    )
    plan = _edit(
        project,
        tmp_path,
        "dialogue.room_tone_bridge",
        instance="tone-auto",
        selection={"tracks": ["A1"]},
        inputs={},
        action="apply",
    )
    metadata = plan.instance.metadata
    assert metadata["gap_count"] == 1
    assert metadata["tone_source"] == "quietest_source"
    assert metadata["fallback"] is True
    clip = _track(plan.project.sequence("main"), "A1").clips[1]
    assert clip.asset == "talk"
    assert 0.4 <= clip.source_in <= 0.6
    assert clip.source_in < 1.5
