import json
import math
import shutil
import struct
import wave
from fractions import Fraction

import pytest

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit, RetimeSegments

AUDIO_COMPONENTS = [
    "audio.cleanup",
    "audio.deess",
    "audio.mastering",
    "audio.leveling",
    "audio.shortening",
]


def _load(relative):
    data = json.loads((BUNDLED_PACKAGES / relative).read_text(encoding="utf8"))
    return data, Project.model_validate(data["project"])


def _apply(
    data,
    project,
    root,
    *,
    action="apply",
    params=None,
    inputs=None,
    selection=None,
    instance=None,
    reset=None,
):
    request = data["request"]
    edit = ComponentEdit(
        op="component",
        component=request["component"],
        instance=request.get("instance") if instance is None else instance,
        preset=request.get("preset"),
        selection=request.get("selection", {}) if selection is None else selection,
        inputs=request.get("inputs", {}) if inputs is None else inputs,
        params=request.get("params", {}) if params is None else params,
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


def _assert_samples(keys, sample_rate):
    for item in keys:
        sample = Fraction(item["at"]) * sample_rate
        assert sample.denominator == 1, item


def _write_two_level_wav(path, rate=16000):
    frames = rate * 2
    samples = []
    for index in range(frames):
        amplitude = 0.05 if index < rate else 0.5
        value = amplitude * math.sin(2 * math.pi * 440 * index / rate)
        samples.append(int(value * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"".join(struct.pack("<h", item) for item in samples))


def test_audio_family_packages_are_complete_and_presets_validate():
    registry = Registry()
    for component in AUDIO_COMPONENTS:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.cost.get("class") == "local"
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


def test_audio_family_examples_apply_expected_metadata_and_roundtrip(tmp_path):
    examples = {
        "audio.cleanup": "audio/cleanup/examples/dialogue.json",
        "audio.deess": "audio/deess/examples/sibilant.json",
        "audio.mastering": "audio/mastering/examples/finish.json",
        "audio.leveling": "audio/leveling/examples/precomputed.json",
        "audio.shortening": "audio/shortening/examples/music_bed.json",
    }
    for component, relative in examples.items():
        data, project = _load(relative)
        plan = _apply(data, project, tmp_path)
        _assert_expected(data, plan)
        assert plan.report["component"] == component
        assert plan.proposal.operations
        assert plan.project.model_dump(mode="json") == json.loads(
            plan.project.model_dump_json()
        )


# ---------------------------------------------------------------------------
# audio.cleanup / audio.deess / audio.mastering
# ---------------------------------------------------------------------------


def test_cleanup_preserves_other_mix_fields_and_update_is_not_cumulative(tmp_path):
    data, project = _load("audio/cleanup/examples/dialogue.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    mix = _get(plan.project, "sequences/main/tracks/A1/mix")
    assert mix == {
        "gain_db": -2.0,
        "gain_keys": [],
        "pan": 0.2,
        "highpass": 80,
        "eq": [1.0, 0.0, -0.5],
        "denoise": True,
        "deess": False,
        "compress": False,
        "limit": False,
        "fade_in": 2,
        "fade_out": 0,
    }
    assert plan.proposal.operations[0].track == "A1"
    updated = _edit(
        plan.project,
        tmp_path,
        "audio.cleanup",
        instance="cleanup-main",
        action="update",
        params={"low_eq_db": -2.0, "presence_eq_db": 1.5, "high_eq_db": 1.0},
    )
    mix_updated = _get(updated.project, "sequences/main/tracks/A1/mix")
    assert mix_updated["eq"] == [-1.0, 1.5, 0.5]
    assert mix_updated["gain_db"] == -2.0
    assert mix_updated["pan"] == 0.2
    assert mix_updated["fade_in"] == 2
    assert updated.instance.metadata["changed_fields"] == ["eq"]
    # Reapplying the same parameters recomputes from the original baseline.
    again = _edit(
        updated.project,
        tmp_path,
        "audio.cleanup",
        instance="cleanup-main",
        action="update",
        params={"low_eq_db": -2.0, "presence_eq_db": 1.5, "high_eq_db": 1.0},
    )
    assert _get(again.project, "sequences/main/tracks/A1/mix") == mix_updated


def test_cleanup_highpass_floor_eq_clamp_noop_and_locked_skip(tmp_path):
    data, project = _load("audio/cleanup/examples/dialogue.json")
    base = _manual(
        project,
        "sequences/main/tracks/A1/mix",
        {
            "gain_db": -2.0,
            "pan": 0.2,
            "highpass": 120,
            "denoise": True,
            "eq": [20.0, 0.0, 0.0],
            "fade_in": 2,
        },
    )
    clamped = _apply(data, base, tmp_path, params={"low_eq_db": 12.0})
    mix = _get(clamped.project, "sequences/main/tracks/A1/mix")
    assert mix["highpass"] == 120
    assert mix["denoise"] is True
    assert mix["eq"] == [24.0, 0.0, 0.0]
    assert mix["gain_db"] == -2.0 and mix["pan"] == 0.2
    assert clamped.instance.metadata["changed_fields"] == ["eq"]
    assert clamped.instance.metadata["results"][0]["clamped_eq"] is True

    noop_base = _manual(
        project,
        "sequences/main/tracks/A1/mix",
        {
            "gain_db": -2.0,
            "pan": 0.2,
            "highpass": 80,
            "denoise": True,
            "eq": [1.0, 0.0, -0.5],
            "fade_in": 2,
        },
    )
    noop = _apply(data, noop_base, tmp_path)
    assert noop.proposal.operations == ()
    assert noop.instance.metadata["changed_fields"] == []
    assert noop.instance.metadata["changed_count"] == 0
    assert noop.instance.metadata["fallback"] is False
    assert any(hint.kind == "review" for hint in noop.proposal.hints)

    locked = _manual(project, "sequences/main/tracks/A1/locked", True)
    skipped = _apply(data, locked, tmp_path)
    assert skipped.proposal.operations == ()
    assert skipped.instance.metadata["fallback"] is True
    assert skipped.instance.metadata["skipped_locked"] == 1
    assert skipped.instance.metadata["applied_count"] == 0
    assert any(hint.kind == "fallback" for hint in skipped.proposal.hints)


def test_cleanup_ownership_override_reset_and_delete(tmp_path):
    data, project = _load("audio/cleanup/examples/dialogue.json")
    plan = _apply(data, project, tmp_path)
    path = "sequences/main/tracks/A1/mix/highpass"
    manual = _manual(plan.project, path, 150)
    reapply = _edit(
        manual,
        tmp_path,
        "audio.cleanup",
        instance="cleanup-main",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path) == 150
    reset = _edit(
        reapply.project,
        tmp_path,
        "audio.cleanup",
        instance="cleanup-main",
        action="reset",
        reset=(path,),
    )
    assert _get(reset.project, path) == 80
    deleted = _edit(
        plan.project,
        tmp_path,
        "audio.cleanup",
        instance="cleanup-main",
        action="delete",
    )
    restored = _get(deleted.project, "sequences/main/tracks/A1/mix")
    assert restored["highpass"] == 40
    assert restored["denoise"] is False
    assert restored["eq"] == [1.0, 0.0, -0.5]
    assert restored["gain_db"] == -2.0
    assert deleted.project.components == ()


def test_deess_preserves_low_mid_and_other_mix_fields(tmp_path):
    data, project = _load("audio/deess/examples/sibilant.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    mix = _get(plan.project, "sequences/main/tracks/A1/mix")
    assert mix["deess"] is True
    assert mix["eq"] == [-1.0, 1.5, -2.0]
    assert mix["gain_db"] == -3.0
    assert mix["pan"] == 0.25
    assert mix["highpass"] == 70
    result = plan.instance.metadata["results"][0]
    assert result["low_shelf_db"] == -1.0
    assert result["presence_db"] == 1.5
    assert result["high_shelf_db"] == -2.0
    updated = _edit(
        plan.project,
        tmp_path,
        "audio.deess",
        instance="deess-main",
        action="update",
        params={"attenuation_db": 6.0},
    )
    updated_mix = _get(updated.project, "sequences/main/tracks/A1/mix")
    # Attenuation layers onto the original +2 dB shelf, not the previous -2 dB result.
    assert updated_mix["eq"] == [-1.0, 1.5, -4.0]
    assert updated_mix["gain_db"] == -3.0
    assert updated_mix["pan"] == 0.25


def test_deess_clamps_high_shelf_and_skips_locked_track(tmp_path):
    data, project = _load("audio/deess/examples/sibilant.json")
    floor_base = _manual(project, "sequences/main/tracks/A1/mix/eq", [0.0, 0.0, -22.0])
    plan = _apply(data, floor_base, tmp_path)
    mix = _get(plan.project, "sequences/main/tracks/A1/mix")
    assert mix["eq"] == [0.0, 0.0, -24.0]
    assert mix["deess"] is True
    assert plan.instance.metadata["results"][0]["clamped"] is True
    assert plan.instance.metadata["changed_fields"] == ["deess", "eq"]

    locked = _manual(project, "sequences/main/tracks/A1/locked", True)
    skipped = _apply(data, locked, tmp_path)
    assert skipped.proposal.operations == ()
    assert skipped.instance.metadata["fallback"] is True
    assert skipped.instance.metadata["skipped_locked"] == 1
    assert skipped.instance.metadata["applied_count"] == 0
    assert any(hint.kind == "fallback" for hint in skipped.proposal.hints)


def test_deess_ownership_override_and_delete_restore_mix(tmp_path):
    data, project = _load("audio/deess/examples/sibilant.json")
    plan = _apply(data, project, tmp_path)
    path = "sequences/main/tracks/A1/mix/eq"
    manual = _manual(plan.project, path, [-1.0, 1.5, -5.0])
    reapply = _edit(manual, tmp_path, "audio.deess", instance="deess-main", action="reapply")
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path) == [-1.0, 1.5, -5.0]
    reset = _edit(
        reapply.project,
        tmp_path,
        "audio.deess",
        instance="deess-main",
        action="reset",
        reset=(path,),
    )
    assert _get(reset.project, path) == [-1.0, 1.5, -2.0]
    deleted = _edit(
        plan.project, tmp_path, "audio.deess", instance="deess-main", action="delete"
    )
    original = _get(deleted.project, "sequences/main/tracks/A1/mix")
    assert original["deess"] is False
    assert original["eq"] == [-1.0, 1.5, 2.0]
    assert original["gain_db"] == -3.0
    assert deleted.project.components == ()


def test_mastering_example_preserves_existing_master_fields(tmp_path):
    data, project = _load("audio/mastering/examples/finish.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    assert seq.lufs == -14.0
    assert seq.master.gain_db == -2.0
    assert seq.master.compress is True
    assert seq.master.limit is True
    assert seq.master.eq == (0.0, 0.0, 0.0)
    assert seq.master.pan == 0.1
    assert seq.master.highpass == 40
    assert seq.master.denoise is True
    assert seq.master.deess is True
    assert seq.master.fade_in == 4 and seq.master.fade_out == 3
    assert [(str(key.at), key.gain_db) for key in seq.master.gain_keys] == [("0", 1.0)]
    operation = plan.proposal.operations[0]
    assert operation.op == "mix"
    assert operation.track is None and operation.clip_id is None
    assert operation.lufs == -14.0
    assert operation.settings == seq.master


def test_mastering_ownership_override_reset_and_delete(tmp_path):
    data, project = _load("audio/mastering/examples/finish.json")
    plan = _apply(data, project, tmp_path)
    manual = _manual(plan.project, "sequences/main/lufs", -20.0)
    manual = _manual(manual, "sequences/main/master/gain_db", -4.0)
    reapply = _edit(
        manual,
        tmp_path,
        "audio.mastering",
        instance="master-main",
        action="reapply",
    )
    overrides = {item["path"]: item for item in reapply.report["overrides"]}
    assert set(overrides) == {
        "sequences/main/lufs",
        "sequences/main/master/gain_db",
    }
    assert all(item["restored"] is True for item in overrides.values())
    assert _get(reapply.project, "sequences/main/lufs") == -20.0
    assert _get(reapply.project, "sequences/main/master/gain_db") == -4.0
    reset = _edit(
        reapply.project,
        tmp_path,
        "audio.mastering",
        instance="master-main",
        action="reset",
        reset=("sequences/main/lufs",),
    )
    assert _get(reset.project, "sequences/main/lufs") == -14.0
    # The untouched manual gain override is still preserved by reset.
    assert _get(reset.project, "sequences/main/master/gain_db") == -4.0
    deleted = _edit(
        plan.project,
        tmp_path,
        "audio.mastering",
        instance="master-main",
        action="delete",
    )
    seq = deleted.project.sequence("main")
    assert seq.lufs == -16.0
    assert seq.master.gain_db == -2.0
    assert seq.master.compress is False
    assert seq.master.limit is False
    assert seq.master.eq == (0.0, 0.0, 0.0)
    assert seq.master.pan == 0.1 and seq.master.highpass == 40
    assert seq.master.fade_in == 4 and seq.master.fade_out == 3
    assert [(str(key.at), key.gain_db) for key in seq.master.gain_keys] == [("0", 1.0)]
    assert deleted.project.components == ()


def test_mastering_loudness_validation_boundaries_and_disable_normalization(tmp_path):
    data, project = _load("audio/mastering/examples/finish.json")
    for bad in (-4.0, -80.0, 0.0):
        with pytest.raises(ValueError, match="Invalid parameters|target_lufs"):
            _edit(
                project,
                tmp_path,
                "audio.mastering",
                instance=f"bad-{bad}",
                preset="default",
                selection={"tracks": ["A1"]},
                params={"target_lufs": bad},
            )
    for boundary in (-70.0, -5.0):
        plan = _edit(
            project,
            tmp_path,
            "audio.mastering",
            instance=f"boundary-{boundary}",
            preset="default",
            selection={"tracks": ["A1"]},
            params={"target_lufs": boundary},
        )
        assert plan.instance.metadata["target_lufs"] == boundary
        assert plan.instance.metadata["loudness_valid"] is True
        assert plan.project.sequence("main").lufs == boundary
        if boundary > -9.0:
            assert any(hint.kind == "review" for hint in plan.proposal.hints)
    disabled = _edit(
        project,
        tmp_path,
        "audio.mastering",
        instance="no-lufs",
        preset="default",
        selection={"tracks": ["A1"]},
        params={"target_lufs": None},
    )
    assert disabled.project.sequence("main").lufs is None
    assert disabled.instance.metadata["target_lufs"] is None
    assert disabled.instance.metadata["loudness_normalized"] is False
    assert disabled.instance.metadata["loudness_valid"] is True
    assert disabled.proposal.operations[0].lufs is None

    high_gain = _manual(project, "sequences/main/master/gain_db", 40.0)
    with pytest.raises(ValueError, match="outside the supported range"):
        _edit(
            high_gain,
            tmp_path,
            "audio.mastering",
            instance="gain-overflow",
            preset="default",
            selection={"tracks": ["A1"]},
            params={"gain_db": 24.0},
        )
    high_eq = _manual(project, "sequences/main/master/eq", [20.0, 0.0, 0.0])
    with pytest.raises(ValueError, match="outside the supported range"):
        _edit(
            high_eq,
            tmp_path,
            "audio.mastering",
            instance="eq-overflow",
            preset="default",
            selection={"tracks": ["A1"]},
            params={"eq_low_db": 12.0},
        )


# ---------------------------------------------------------------------------
# audio.leveling
# ---------------------------------------------------------------------------


def test_leveling_example_keys_roundtrip_and_manual_base_merge(tmp_path):
    data, project = _load("audio/leveling/examples/precomputed.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    keys = _get(plan.project, "sequences/main/tracks/A1/clips/line/mix/gain_keys")
    assert keys == [
        {"at": "0", "gain_db": 7.0},
        {"at": "1/2", "gain_db": -9.0},
        {"at": "1", "gain_db": -1.0},
        {"at": "3/2", "gain_db": 1.0},
    ]
    _assert_samples(keys, 48000)
    mix = _get(plan.project, "sequences/main/tracks/A1/clips/line/mix")
    assert mix["gain_db"] == -1.0
    assert mix["pan"] == 0.1
    operation = plan.proposal.operations[0]
    assert operation.op == "mix" and operation.track == "A1"
    assert operation.clip_id == "line"
    assert len(operation.settings.gain_keys) == 4
    owned = plan.project.components[0].fields[0]
    assert owned.path == ("sequences/main/tracks/A1/clips/line/mix/gain_keys")
    assert owned.existed is True
    assert owned.original == [{"at": "0", "gain_db": -1.0}]
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())


def test_leveling_merges_non_frame_aligned_base_key_on_exact_sample_clock(tmp_path):
    data, project = _load("audio/leveling/examples/precomputed.json")
    base = _manual(
        project,
        "sequences/main/tracks/A1/clips/line/mix/gain_keys",
        [{"at": "1/3", "gain_db": -2.0}],
    )
    plan = _apply(
        data,
        base,
        tmp_path,
        params={"max_gain_db": 12.0, "min_gain_db": -12.0},
    )
    keys = _get(plan.project, "sequences/main/tracks/A1/clips/line/mix/gain_keys")
    assert [item["at"] for item in keys] == ["0", "1/3", "1/2", "1", "3/2"]
    _assert_samples(keys, 48000)
    assert keys[0]["gain_db"] == pytest.approx(6.0)
    assert keys[1]["gain_db"] == pytest.approx(-4.666666667, abs=1e-8)
    assert keys[2]["gain_db"] == pytest.approx(-10.0)
    assert plan.instance.metadata["base_keys"] == 1
    assert plan.instance.metadata["gain_key_count"] == 5
    assert plan.instance.metadata["sample_boundaries"] == [0, 24000, 48000, 72000]


def test_leveling_clamps_gates_and_ownership_override_reset_delete(tmp_path):
    data, project = _load("audio/leveling/examples/precomputed.json")
    plan = _apply(data, project, tmp_path)
    clamped = _manual(
        project,
        "sequences/main/tracks/A1/clips/line/mix/gain_keys",
        [],
    )
    doc = clamped.model_dump(mode="json")
    doc["sequences"][0]["tracks"][0]["clips"][0]["mix"]["gain_keys"] = []
    project = Project.model_validate(doc)
    extreme = _apply(
        data,
        project,
        tmp_path,
        selection={"clips": ["line"]},
        inputs={
            "levels": {
                "line": [
                    {"frame": 0, "rms_db": -40.0},
                    {"frame": 12, "rms_db": -2.0},
                    {"frame": 24, "rms_db": -60.0},
                ]
            }
        },
        params={
            "target_db": -18.0,
            "min_gain_db": -12.0,
            "max_gain_db": 12.0,
            "gate_db": -50.0,
        },
    )
    keys = _get(extreme.project, "sequences/main/tracks/A1/clips/line/mix/gain_keys")
    assert [item["gain_db"] for item in keys] == [12.0, -12.0, 0.0]
    metrics = extreme.instance.metadata
    assert metrics["gated_windows"] == 1
    assert metrics["results"][0]["min_added_gain_db"] == -12.0
    assert metrics["results"][0]["max_added_gain_db"] == 12.0

    path = "sequences/main/tracks/A1/clips/line/mix/gain_keys"
    manual = _manual(
        plan.project,
        path,
        [{"at": "1/4", "gain_db": -5.0}],
    )
    reapply = _edit(
        manual,
        tmp_path,
        "audio.leveling",
        instance="level-main",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path) == [{"at": "1/4", "gain_db": -5.0}]
    reset = _edit(
        reapply.project,
        tmp_path,
        "audio.leveling",
        instance="level-main",
        action="reset",
        reset=(path,),
    )
    generated = _get(reset.project, path)
    assert len(generated) == 4
    assert generated[0] == {"at": "0", "gain_db": 7.0}
    deleted = _edit(
        plan.project,
        tmp_path,
        "audio.leveling",
        instance="level-main",
        action="delete",
    )
    assert _get(deleted.project, path) == [{"at": "0", "gain_db": -1.0}]
    assert deleted.project.components == ()


def test_leveling_update_recomputes_target_from_original_base(tmp_path):
    data, project = _load("audio/leveling/examples/precomputed.json")
    plan = _apply(data, project, tmp_path)
    updated = _edit(
        plan.project,
        tmp_path,
        "audio.leveling",
        instance="level-main",
        action="update",
        params={"target_db": -20.0},
    )
    keys = _get(updated.project, "sequences/main/tracks/A1/clips/line/mix/gain_keys")
    assert keys == [
        {"at": "0", "gain_db": 5.0},
        {"at": "1/2", "gain_db": -11.0},
        {"at": "1", "gain_db": -1.0},
        {"at": "3/2", "gain_db": -1.0},
    ]
    assert updated.instance.metadata["target_db"] == -20.0
    # Update without new inputs reuses the persisted precomputed levels.
    assert updated.instance.metadata["level_source"] == "inputs"


def test_leveling_decode_fallback_missing_levels_locked_and_validation(tmp_path):
    data, project = _load("audio/leveling/examples/precomputed.json")
    fallback = _apply(
        data,
        project,
        tmp_path,
        selection={"clips": ["line"]},
        inputs={},
    )
    assert fallback.proposal.operations == ()
    assert fallback.proposal.generated == ()
    metadata = fallback.instance.metadata
    assert metadata["fallback"] is True
    assert metadata["applied_count"] == 0
    assert metadata["target_count"] == 1
    assert metadata["fallback_count"] == 1
    assert metadata["failures"][0]["reason"] == "decode_unavailable"
    assert [task.provider for task in fallback.proposal.tasks] == ["audio-levels"]
    assert fallback.proposal.tasks[0].kind == "measure"
    assert fallback.proposal.tasks[0].asset == "mic"
    assert any(hint.kind == "fallback" and hint.fallback for hint in fallback.proposal.hints)
    assert fallback.project.model_dump(mode="json") == json.loads(
        fallback.project.model_dump_json()
    )

    doc = project.model_dump(mode="json")
    second_clip = {
        "id": "line2",
        "asset": "mic",
        "span": {"start": 48, "end": 96},
    }
    doc["sequences"][0]["tracks"][0]["clips"].append(second_clip)
    two = Project.model_validate(doc)
    partial = _edit(
        two,
        tmp_path,
        "audio.leveling",
        instance="partial",
        preset="default",
        selection={"clips": ["line", "line2"]},
        inputs={"levels": [{"clip": "line", "frame": 0, "rms_db": -24.0}]},
    )
    assert partial.instance.metadata["applied_count"] == 1
    assert partial.instance.metadata["fallback"] is True
    assert partial.instance.metadata["fallback_count"] == 1
    assert partial.instance.metadata["failures"][0]["reason"] == "missing_levels"
    assert partial.instance.metadata["failures"][0]["clip"] == "line2"

    locked = _manual(project, "sequences/main/tracks/A1/locked", True)
    skipped = _apply(data, locked, tmp_path)
    assert skipped.proposal.operations == ()
    assert skipped.instance.metadata["fallback"] is True
    assert skipped.instance.metadata["skipped_locked"] == 1
    assert skipped.instance.metadata["failures"][0]["reason"] == "locked"
    assert skipped.proposal.tasks == ()
    assert any(hint.kind == "fallback" for hint in skipped.proposal.hints)

    with pytest.raises(ValueError, match="Duplicate"):
        _apply(
            data,
            project,
            tmp_path,
            selection={"clips": ["line"]},
            inputs={
                "levels": {
                    "line": [
                        {"frame": 0, "rms_db": -20.0},
                        {"frame": 0, "rms_db": -22.0},
                    ]
                }
            },
        )
    with pytest.raises(ValueError, match="outside clip"):
        _apply(
            data,
            project,
            tmp_path,
            selection={"clips": ["line"]},
            inputs={"levels": {"line": [{"frame": 48, "rms_db": -20.0}]}},
        )
    with pytest.raises(ValueError, match="between -240 and 0"):
        _apply(
            data,
            project,
            tmp_path,
            selection={"clips": ["line"]},
            inputs={"levels": {"line": [{"frame": 0, "rms_db": 3.0}]}},
        )
    with pytest.raises(ValueError, match="non-empty list"):
        _apply(
            data,
            project,
            tmp_path,
            selection={"clips": ["line"]},
            inputs={"levels": {"line": []}},
        )
    with pytest.raises(ValueError, match="min_gain_db"):
        _edit(
            project,
            tmp_path,
            "audio.leveling",
            preset="default",
            selection={"clips": ["line"]},
            params={"min_gain_db": 5.0, "max_gain_db": 2.0},
        )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required for source decoding")
def test_leveling_decodes_real_wav_windows_at_exact_sample_boundaries(tmp_path):
    _write_two_level_wav(tmp_path / "tone.wav")
    asset = Asset(id="tone", path="tone.wav", duration=2, streams=["audio"])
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
                            Clip(
                                id="voice",
                                asset="tone",
                                span=FrameRange(start=0, end=48),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    plan = _edit(
        project,
        tmp_path,
        "audio.leveling",
        instance="decode-main",
        preset="default",
        selection={"tracks": ["A1"], "clips": ["voice"]},
        params={
            "target_db": -12.0,
            "window_ms": 250,
            "hop_ms": 250,
            "max_gain_db": 12.0,
            "min_gain_db": -12.0,
            "gate_db": -60.0,
        },
    )
    metadata = plan.instance.metadata
    assert metadata["level_source"] == "decoded"
    assert metadata["fallback"] is False
    assert metadata["applied_count"] == 1
    assert metadata["window_count"] == 8
    assert metadata["added_key_count"] == 8
    assert metadata["base_keys"] == 0
    assert metadata["gain_key_count"] == 8
    assert metadata["sample_boundaries"] == [0, 12000, 24000, 36000, 48000, 60000, 72000, 84000]
    keys = _get(plan.project, "sequences/main/tracks/A1/clips/voice/mix/gain_keys")
    _assert_samples(keys, 48000)
    assert len(keys) == 8
    assert all(item["gain_db"] == 12.0 for item in keys[:4])
    assert all(item["gain_db"] < -2.0 for item in keys[4:])
    assert metadata["gated_windows"] == 0


# ---------------------------------------------------------------------------
# audio.shortening
# ---------------------------------------------------------------------------


def test_shortening_example_retime_integration_length_fades_and_roundtrip(tmp_path):
    data, project = _load("audio/shortening/examples/music_bed.json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    operations = plan.proposal.operations
    assert [operation.op for operation in operations] == [
        "retime_segments",
        "mix",
        "mix",
    ]
    retime = operations[0]
    assert isinstance(retime, RetimeSegments)
    assert retime.sequence == "main" and retime.track == "A1"
    assert retime.clip_id == "bed" and retime.replace == ()
    assert len(retime.segments) == 2
    first, second = retime.segments
    assert first.id == "bed"
    assert first.span == FrameRange(start=0, end=12)
    assert first.source_in == Fraction(0) and first.rate == 1
    assert first.end_rate is None
    assert second.id == "bed.cut1"
    assert second.span == FrameRange(start=12, end=72)
    assert second.source_in == Fraction(3, 2) and second.rate == 1
    assert second.end_rate is None

    sequence = plan.project.sequence("main")
    assert sequence.duration_frames == 72
    clips = sequence.tracks[0].clips
    assert [clip.id for clip in clips] == ["bed", "bed.cut1"]
    assert [(clip.span.start, clip.span.end) for clip in clips] == [(0, 12), (12, 72)]
    assert str(clips[0].source_in) == "0"
    assert str(clips[1].source_in) == "3/2"
    assert clips[0].mix.fade_in == 4 and clips[0].mix.fade_out == 2
    assert clips[1].mix.fade_in == 2 and clips[1].mix.fade_out == 6
    for clip in clips:
        assert clip.mix.gain_db == -1.0
        assert clip.mix.highpass == 50
    metadata = plan.instance.metadata
    assert metadata["removed_phrases"] == [
        {"start": 12, "end": 24},
        {"start": 24, "end": 36},
    ]
    assert metadata["drop_span"] == {"start": 12, "end": 36}
    assert metadata["tail_trim_span"] is None
    assert metadata["segments"][0]["source_in"] == "0"
    assert metadata["segments"][1]["source_in"] == "3/2"
    assert metadata["segments"][1]["span"] == {"start": 12, "end": 72}
    assert metadata["baseline_clip"]["span"] == {"start": 0, "end": 96}
    assert plan.project.model_dump(mode="json") == json.loads(plan.project.model_dump_json())


def test_shortening_update_override_reset_delete_and_constant_rate_mapping(tmp_path):
    data, project = _load("audio/shortening/examples/music_bed.json")
    plan = _apply(data, project, tmp_path)
    path = "sequences/main/tracks/A1/clips/bed/source_in"
    manual = _manual(plan.project, path, "1/4")
    reapply = _edit(
        manual,
        tmp_path,
        "audio.shortening",
        instance="shorten-main",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path) == "1/4"
    reset = _edit(
        reapply.project,
        tmp_path,
        "audio.shortening",
        instance="shorten-main",
        action="reset",
        reset=(path,),
    )
    assert _get(reset.project, path) == "0"
    updated = _edit(
        plan.project,
        tmp_path,
        "audio.shortening",
        instance="shorten-main",
        action="update",
        params={"target_end_frame": 60},
    )
    retime = updated.proposal.operations[0]
    assert isinstance(retime, RetimeSegments)
    assert retime.replace == ("bed.cut1",)
    assert [segment.id for segment in retime.segments] == ["bed", "bed.cut1"]
    assert str(retime.segments[1].source_in) == "2"
    assert updated.project.sequence("main").duration_frames == 60
    assert updated.instance.metadata["removed_frames"] == 36
    assert updated.instance.metadata["tail_trim_frames"] == 0
    updated_clips = updated.project.sequence("main").tracks[0].clips
    assert [(clip.id, clip.span.start, clip.span.end) for clip in updated_clips] == [
        ("bed", 0, 12),
        ("bed.cut1", 12, 60),
    ]
    assert updated_clips[0].mix.fade_in == 4 and updated_clips[0].mix.fade_out == 2
    assert updated_clips[1].mix.fade_in == 2 and updated_clips[1].mix.fade_out == 6
    deleted = _edit(
        updated.project,
        tmp_path,
        "audio.shortening",
        instance="shorten-main",
        action="delete",
    )
    restored_clips = deleted.project.sequence("main").tracks[0].clips
    assert len(restored_clips) == 1
    restored = restored_clips[0]
    assert restored.id == "bed"
    assert restored.span == FrameRange(start=0, end=96)
    assert restored.source_in == 0 and restored.rate == 1
    assert restored.end_rate is None
    assert restored.mix.gain_db == -1.0
    assert restored.mix.fade_in == 4 and restored.mix.fade_out == 6
    assert restored.mix.highpass == 50
    assert deleted.project.components == ()

    # Non-unit constant speed and nonzero source offset map exactly to source time.
    doc = project.model_dump(mode="json")
    doc["assets"][0]["duration"] = 10
    clip_doc = doc["sequences"][0]["tracks"][0]["clips"][0]
    clip_doc["source_in"] = "1/2"
    clip_doc["rate"] = "2"
    clip_doc["end_rate"] = "2"
    shifted = Project.model_validate(doc)
    scaled = _edit(
        shifted,
        tmp_path,
        "audio.shortening",
        instance="scaled",
        preset="default",
        selection={"clips": ["bed"]},
        inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
        params={"target_end_frame": 60},
    )
    scaled_segments = scaled.proposal.operations[0].segments
    assert [str(segment.source_in) for segment in scaled_segments] == ["1/2", "9/2"]
    assert [segment.rate for segment in scaled_segments] == [Fraction(2), Fraction(2)]
    assert [segment.end_rate for segment in scaled_segments] == [Fraction(2), Fraction(2)]
    assert [segment.span for segment in scaled_segments] == [
        FrameRange(start=0, end=12),
        FrameRange(start=12, end=60),
    ]


def test_shortening_tail_only_grid_fallback_observations_and_ripple(tmp_path):
    data, project = _load("audio/shortening/examples/music_bed.json")
    tail = _edit(
        project,
        tmp_path,
        "audio.shortening",
        instance="tail-only",
        preset="default",
        selection={"clips": ["bed"]},
        inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
        params={"target_end_frame": 92},
    )
    metadata = tail.instance.metadata
    assert metadata["tail_only"] is True
    assert metadata["fallback"] is True
    assert metadata["removed_frames"] == 0
    assert metadata["tail_trim_frames"] == 4
    assert metadata["output_length_frames"] == 92
    assert metadata["segment_ids"] == ["bed"]
    assert metadata["tail_trim_span"] == {"start": 92, "end": 96}
    assert metadata["fallback_reasons"] == ["tail"]
    assert any(hint.kind == "fallback" for hint in tail.proposal.hints)
    tail_clip = tail.project.sequence("main").tracks[0].clips[0]
    assert tail_clip.id == "bed"
    assert tail_clip.span == FrameRange(start=0, end=92)
    assert str(tail_clip.source_in) == "0"
    assert tail_clip.mix.fade_in == 4 and tail_clip.mix.fade_out == 6
    assert tail_clip.mix.gain_db == -1.0

    grid = _edit(
        project,
        tmp_path,
        "audio.shortening",
        instance="grid",
        preset="grid-fallback",
        selection={"clips": ["bed"]},
        inputs={},
        params={"target_end_frame": 72},
    )
    grid_meta = grid.instance.metadata
    assert grid_meta["grid_used"] is True
    assert grid_meta["fallback"] is True
    assert grid_meta["missing_beats"] is True
    assert grid_meta["beat_source"] == "grid"
    assert grid_meta["removed_frames"] == 24
    assert grid_meta["output_length_frames"] == 72
    assert [task.provider for task in grid.proposal.tasks] == ["beat-grid"]
    assert any(hint.kind == "fallback" for hint in grid.proposal.hints)
    assert grid.project.sequence("main").duration_frames == 72

    doc = project.model_dump(mode="json")
    doc["observations"] = [
        {
            "id": f"beat-{frame}",
            "kind": "beat",
            "asset": "music",
            "stream": "audio",
            "start": str(Fraction(frame, 24)),
        }
        for frame in range(12, 85, 12)
    ]
    observed = Project.model_validate(doc)
    from_observations = _edit(
        observed,
        tmp_path,
        "audio.shortening",
        instance="observed",
        preset="default",
        selection={"clips": ["bed"]},
        inputs={},
        params={"target_end_frame": 72},
    )
    obs_meta = from_observations.instance.metadata
    assert obs_meta["beat_source"] == "observations"
    assert obs_meta["missing_beats"] is False
    assert obs_meta["grid_used"] is False
    assert obs_meta["fallback"] is False
    assert obs_meta["removed_frames"] == 24
    assert obs_meta["segment_ids"] == ["bed", "bed.cut1"]
    assert from_observations.proposal.tasks == ()
    assert from_observations.project.sequence("main").duration_frames == 72

    ripple_doc = project.model_dump(mode="json")
    ripple_doc["sequences"][0]["tracks"][0]["clips"].append(
        {"id": "tag", "asset": "music", "span": {"start": 96, "end": 120}}
    )
    ripple_project = Project.model_validate(ripple_doc)
    rippled = _edit(
        ripple_project,
        tmp_path,
        "audio.shortening",
        instance="ripple",
        preset="ripple",
        selection={"clips": ["bed"]},
        inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
        params={"target_end_frame": 72},
    )
    clips = rippled.project.sequence("main").tracks[0].clips
    assert [(clip.id, clip.span.start, clip.span.end) for clip in clips] == [
        ("bed", 0, 12),
        ("bed.cut1", 12, 72),
        ("tag", 72, 96),
    ]
    assert clips[0].mix.fade_in == 4 and clips[0].mix.fade_out == 0
    assert clips[1].mix.fade_in == 0 and clips[1].mix.fade_out == 6
    assert rippled.instance.metadata["ripple"] is True
    assert rippled.instance.metadata["join_fade_frames"] == 0
    assert rippled.project.sequence("main").duration_frames == 96


def test_shortening_missing_beats_fallback_and_validation_errors(tmp_path):
    data, project = _load("audio/shortening/examples/music_bed.json")
    fallback = _edit(
        project,
        tmp_path,
        "audio.shortening",
        instance="missing",
        preset="default",
        selection={"clips": ["bed"]},
        inputs={},
        params={"target_end_frame": 72},
    )
    assert fallback.proposal.operations == ()
    assert fallback.proposal.generated == ()
    assert fallback.proposal.tasks
    assert fallback.proposal.tasks[0].provider == "beat-grid"
    assert fallback.proposal.tasks[0].asset == "music"
    assert fallback.proposal.tasks[0].stream == "audio"
    assert any(hint.kind == "fallback" and hint.fallback for hint in fallback.proposal.hints)
    metadata = fallback.instance.metadata
    assert metadata["fallback"] is True
    assert metadata["missing_beats"] is True
    assert metadata["grid_used"] is False
    assert metadata["beat_source"] is None
    assert metadata["input_beats"] is None
    assert metadata["output_length_frames"] == 0
    assert metadata["baseline_clip"]["span"] == {"start": 0, "end": 96}
    assert fallback.project.sequence("main").duration_frames == 96
    assert fallback.project.components[0].fields == ()
    assert fallback.project.model_dump(mode="json") == json.loads(
        fallback.project.model_dump_json()
    )

    with pytest.raises(ValueError, match="exactly one"):
        _edit(
            project,
            tmp_path,
            "audio.shortening",
            instance="both-targets",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_end_frame": 72, "target_duration_frames": 48},
        )
    with pytest.raises(ValueError, match="exactly one"):
        _edit(
            project,
            tmp_path,
            "audio.shortening",
            instance="no-target",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
        )
    for bad_end in (0, 96, 120):
        with pytest.raises(ValueError, match="strictly inside"):
            _edit(
                project,
                tmp_path,
                "audio.shortening",
                instance=f"bad-end-{bad_end}",
                preset="default",
                selection={"clips": ["bed"]},
                inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
                params={"target_end_frame": bad_end},
            )
    with pytest.raises(ValueError, match="shorter than"):
        _edit(
            project,
            tmp_path,
            "audio.shortening",
            instance="bad-duration",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_duration_frames": 96},
        )
    with pytest.raises(ValueError, match="not be negative"):
        _edit(
            project,
            tmp_path,
            "audio.shortening",
            instance="bad-beat",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, -12]},
            params={"target_end_frame": 72},
        )
    with pytest.raises(ValueError, match="not be empty"):
        _edit(
            project,
            tmp_path,
            "audio.shortening",
            instance="empty-beats",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": []},
            params={"target_end_frame": 72},
        )
    ramped_doc = project.model_dump(mode="json")
    ramped_doc["sequences"][0]["tracks"][0]["clips"][0]["end_rate"] = "1/2"
    with pytest.raises(ValueError, match="constant-speed"):
        _edit(
            Project.model_validate(ramped_doc),
            tmp_path,
            "audio.shortening",
            instance="ramped",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_end_frame": 72},
        )
    reversed_doc = project.model_dump(mode="json")
    reversed_clip = reversed_doc["sequences"][0]["tracks"][0]["clips"][0]
    reversed_clip["source_in"] = "4"
    reversed_clip["rate"] = "-1"
    with pytest.raises(ValueError, match="forward-playing"):
        _edit(
            Project.model_validate(reversed_doc),
            tmp_path,
            "audio.shortening",
            instance="reversed",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_end_frame": 72},
        )
    locked = _manual(project, "sequences/main/tracks/A1/locked", True)
    with pytest.raises(ValueError, match="locked"):
        _edit(
            locked,
            tmp_path,
            "audio.shortening",
            instance="locked",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_end_frame": 72},
        )
    collision_doc = project.model_dump(mode="json")
    collision_doc["sequences"][0]["tracks"].append(
        {
            "id": "A2",
            "kind": "audio",
            "clips": [
                {
                    "id": "bed.cut1",
                    "asset": "music",
                    "span": {"start": 0, "end": 12},
                }
            ],
        }
    )
    with pytest.raises(ValueError, match="collides"):
        _edit(
            Project.model_validate(collision_doc),
            tmp_path,
            "audio.shortening",
            instance="collision",
            preset="default",
            selection={"clips": ["bed"]},
            inputs={"beats": [0, 12, 24, 36, 48, 60, 72, 84, 96]},
            params={"target_end_frame": 72},
        )
