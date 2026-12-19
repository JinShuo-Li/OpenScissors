import json
from fractions import Fraction

import numpy as np
import pytest

from openscissors import Project
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.composite import transition as render_transition
from openscissors.edit import ComponentEdit

TRANSITION_COMPONENTS = {
    "transitions.dip_to_color": "dip",
    "transitions.luma_reveal": "luma",
    "transitions.directional_wipe": "wipe",
    "transitions.whip_pan": "push",
}

BASE_EXAMPLES = [
    ("transitions/dip_to_color/examples/interview.json", "transitions.dip_to_color"),
    ("transitions/luma_reveal/examples/interview.json", "transitions.luma_reveal"),
    (
        "transitions/directional_wipe/examples/interview.json",
        "transitions.directional_wipe",
    ),
    ("transitions/whip_pan/examples/promo.json", "transitions.whip_pan"),
    (
        "transitions/foreground_occlusion/examples/hidden_cut.json",
        "transitions.foreground_occlusion",
    ),
    (
        "transitions/foreground_occlusion/examples/provided_asset.json",
        "transitions.foreground_occlusion",
    ),
]


def _example(relative):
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


def _track(sequence, track_id):
    return next(track for track in sequence.tracks if track.id == track_id)


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def _two_clip_project(assets=None):
    return Project.model_validate(
        {
            "assets": assets
            or [
                {"id": "a", "kind": "solid", "solid": "#AA4444"},
                {"id": "b", "kind": "solid", "solid": "#4444AA"},
            ],
            "sequences": [
                {
                    "id": "main",
                    "fps": 24,
                    "width": 64,
                    "height": 48,
                    "tracks": [
                        {
                            "id": "V1",
                            "kind": "video",
                            "clips": [
                                {
                                    "id": "left",
                                    "asset": "a",
                                    "span": {"start": 0, "end": 24},
                                },
                                {
                                    "id": "right",
                                    "asset": "b",
                                    "span": {"start": 24, "end": 48},
                                },
                            ],
                        }
                    ],
                }
            ],
        }
    )


def test_transitions_family_packages_are_complete_and_presets_validate():
    ids = set(TRANSITION_COMPONENTS) | {"transitions.foreground_occlusion"}
    registry = Registry()
    for component in ids:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.outputs
        assert registry.skill(component).startswith(f"# {component}")
        examples = registry.examples(component)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == component
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
            assert json.loads(json.dumps(example)) == example
        params_class = registry.load_params_class(component)
        assert "properties" in registry.describe(component, ["schema"])["schema"]
        for name in manifest.presets:
            raw = registry.raw_preset_data(component, name)
            assert raw["version"] == 1 and raw["description"]
            assert raw["params"]
            assert json.loads(json.dumps(raw)) == raw
            validated = params_class.model_validate(raw["params"])
            assert validated.model_dump(mode="json") == raw["params"]


@pytest.mark.parametrize(("relative", "component"), BASE_EXAMPLES)
def test_transition_examples_apply_and_round_trip(relative, component, tmp_path):
    data, project = _example(relative)
    assert data["request"]["component"] == component
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    assert plan.report["instance"]["metadata"] == plan.instance.metadata
    dumped = plan.project.model_dump(mode="json")
    assert dumped == json.loads(plan.project.model_dump_json())
    assert Project.model_validate(dumped).model_dump(mode="json") == dumped
    if component in TRANSITION_COMPONENTS:
        transition = _track(plan.project.sequence("main"), "V1").clips[1].transition
        assert transition is not None
        assert transition.kind == TRANSITION_COMPONENTS[component]
        assert transition.frames == plan.instance.metadata["requested_frames"]
    else:
        track = _track(plan.project.sequence("main"), plan.instance.metadata["track"])
        clip = next(
            item
            for item in track.clips
            if item.id in plan.instance.metadata["clip_ids"]
        )
        assert clip.picture.keys
        assert clip.picture.fit == "cover"


@pytest.mark.parametrize(
    ("relative", "component", "instance"),
    [
        (
            "transitions/dip_to_color/examples/interview.json",
            "transitions.dip_to_color",
            "dip-main",
        ),
        (
            "transitions/luma_reveal/examples/interview.json",
            "transitions.luma_reveal",
            "luma-main",
        ),
        (
            "transitions/directional_wipe/examples/interview.json",
            "transitions.directional_wipe",
            "wipe-main",
        ),
        (
            "transitions/whip_pan/examples/promo.json",
            "transitions.whip_pan",
            "whip-main",
        ),
    ],
)
def test_transition_ownership_override_reset_update_detach_delete(
    relative, component, instance, tmp_path
):
    data, project = _example(relative)
    plan = _apply(data, project, tmp_path)
    expected_kind = TRANSITION_COMPONENTS[component]
    path = "sequences/main/tracks/V1/clips/right/transition"
    assert _get(plan.project, path)["kind"] == expected_kind

    manual = _manual(plan.project, path, None)
    reapply = _edit(
        manual, tmp_path, component, instance=instance, action="reapply"
    )
    assert reapply.report["overrides"][0]["path"] == path
    assert reapply.report["overrides"][0]["restored"] is True
    assert _get(reapply.project, path) is None

    reset = _edit(
        reapply.project,
        tmp_path,
        component,
        instance=instance,
        action="reset",
        reset=(path,),
    )
    assert _get(reset.project, path)["kind"] == expected_kind
    assert _get(reset.project, path)["frames"] == plan.instance.metadata["requested_frames"]

    updated = _edit(
        plan.project,
        tmp_path,
        component,
        instance=instance,
        action="update",
        params={"frames": 6},
    )
    assert updated.instance.metadata["requested_frames"] == 6
    assert updated.instance.metadata["transition_frames"] == 6
    assert _get(updated.project, path)["frames"] == 6

    deleted = _edit(plan.project, tmp_path, component, instance=instance, action="delete")
    assert deleted.project.sequence("main").tracks[0].clips[1].transition is None
    assert deleted.project.components == ()

    detached = _edit(plan.project, tmp_path, component, instance=instance, action="detach")
    assert detached.project.components == ()
    assert detached.project.sequence("main").tracks[0].clips[1].transition.kind == expected_kind


def test_transition_manual_modified_delete_is_preserved(tmp_path):
    data, project = _example("transitions/dip_to_color/examples/interview.json")
    plan = _apply(data, project, tmp_path)
    path = "sequences/main/tracks/V1/clips/right/transition"
    replacement = {
        "kind": "wipe",
        "frames": 6,
        "ease": "linear",
        "blend": "display",
        "direction": "left-to-right",
        "color": "#000000",
        "feather": 0.0,
        "motion_blur": 0.0,
    }
    manual = _manual(plan.project, path, replacement)
    deleted = _edit(
        manual,
        tmp_path,
        "transitions.dip_to_color",
        instance="dip-main",
        action="delete",
    )
    assert deleted.project.components == ()
    assert _get(deleted.project, path)["kind"] == "wipe"
    assert any(item["reason"] == "modified" for item in deleted.report["preserved"])


def test_directional_wipe_and_whip_pan_parameters_and_validation(tmp_path):
    wipe_data, wipe_project = _example(
        "transitions/directional_wipe/examples/interview.json"
    )
    wipe = _apply(
        wipe_data,
        wipe_project,
        tmp_path,
        params={
            "frames": 10,
            "direction": "top-to-bottom",
            "feather": 0.2,
            "ease": "smooth",
            "blend": "linear",
        },
    )
    assert wipe.instance.metadata["direction"] == "top-to-bottom"
    assert wipe.instance.metadata["feather"] == 0.2
    assert wipe.instance.metadata["ease"] == "smooth"
    assert wipe.instance.metadata["blend"] == "linear"
    transition = _track(wipe.project.sequence("main"), "V1").clips[1].transition
    assert transition.direction == "top-to-bottom"
    assert transition.feather == 0.2
    assert transition.ease == "smooth"
    assert transition.blend == "linear"
    with pytest.raises(ValueError):
        _apply(wipe_data, wipe_project, tmp_path, params={"direction": "diagonal"})
    with pytest.raises(ValueError):
        _apply(wipe_data, wipe_project, tmp_path, params={"feather": 0.6})
    with pytest.raises(ValueError):
        _apply(wipe_data, wipe_project, tmp_path, params={"feather": -0.1})

    whip_data, whip_project = _example("transitions/whip_pan/examples/promo.json")
    whip = _apply(
        whip_data,
        whip_project,
        tmp_path,
        params={
            "frames": 8,
            "direction": "bottom-to-top",
            "motion_blur": 0.8,
            "feather": 0.1,
            "ease": "linear",
            "blend": "linear",
        },
    )
    assert whip.instance.metadata["direction"] == "bottom-to-top"
    assert whip.instance.metadata["motion_blur"] == 0.8
    assert whip.instance.metadata["feather"] == 0.1
    assert whip.instance.metadata["ease"] == "linear"
    push = _track(whip.project.sequence("main"), "V1").clips[1].transition
    assert push.kind == "push"
    assert push.direction == "bottom-to-top"
    assert push.motion_blur == 0.8
    assert push.feather == 0.1
    with pytest.raises(ValueError):
        _apply(whip_data, whip_project, tmp_path, params={"motion_blur": 1.5})
    with pytest.raises(ValueError):
        _apply(whip_data, whip_project, tmp_path, params={"direction": "diagonal"})
    with pytest.raises(ValueError):
        _apply(whip_data, whip_project, tmp_path, params={"blend": "nearest"})

    height, width = 32, 48
    a = np.zeros((height, width, 3), dtype=np.uint8)
    b = np.full((height, width, 3), 255, dtype=np.uint8)
    lr = render_transition(a, b, "wipe", 0.25, direction="left-to-right")
    rl = render_transition(a, b, "wipe", 0.25, direction="right-to-left")
    tb = render_transition(a, b, "wipe", 0.25, direction="top-to-bottom")
    assert not np.array_equal(lr, rl)
    assert np.array_equal(lr, np.flip(rl, axis=1))
    assert not np.array_equal(lr, tb)
    sharp = render_transition(a, b, "wipe", 0.25, direction="left-to-right", feather=0.0)
    soft = render_transition(a, b, "wipe", 0.25, direction="left-to-right", feather=0.25)
    assert not np.array_equal(sharp, soft)
    assert np.any((soft > 0) & (soft < 255))
    rng = np.random.default_rng(7)
    noisy_a = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    noisy_b = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    clear = render_transition(noisy_a, noisy_b, "push", 0.5, motion_blur=0.0)
    blurred = render_transition(noisy_a, noisy_b, "push", 0.5, motion_blur=0.8)
    assert not np.array_equal(clear, blurred)
    vertical = render_transition(noisy_a, noisy_b, "push", 0.5, direction="top-to-bottom")
    assert not np.array_equal(clear, vertical)


@pytest.mark.parametrize(
    ("component", "kind"),
    TRANSITION_COMPONENTS.items(),
)
def test_transition_short_handle_fallback_and_strict_skip(component, kind, tmp_path):
    project = Project.model_validate(
        {
            "assets": [
                {
                    "id": "src",
                    "path": "src.mp4",
                    "duration": 2,
                    "streams": ["video"],
                }
            ],
            "sequences": [
                {
                    "id": "main",
                    "fps": 24,
                    "width": 64,
                    "height": 48,
                    "tracks": [
                        {
                            "id": "V1",
                            "kind": "video",
                            "clips": [
                                {
                                    "id": "left",
                                    "asset": "src",
                                    "span": {"start": 0, "end": 24},
                                    "source_in": "0",
                                },
                                {
                                    "id": "right",
                                    "asset": "src",
                                    "span": {"start": 24, "end": 48},
                                    "source_in": "0",
                                },
                            ],
                        }
                    ],
                }
            ],
        }
    )
    plan = _edit(
        project,
        tmp_path,
        component,
        instance="short-handle",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    metadata = plan.instance.metadata
    assert metadata["cut_count"] == 1
    assert metadata["applied_count"] == 1
    assert metadata["fallback"] is True
    assert metadata["cuts"][0]["applied_frames"] == 1
    assert metadata["cuts"][0]["requested_frames"] == metadata["requested_frames"]
    transition = _track(plan.project.sequence("main"), "V1").clips[1].transition
    assert transition.kind == kind
    assert transition.frames == 1
    hint = next(item for item in plan.proposal.hints if item.kind == "fallback")
    assert hint.details["suggested_frames"] == 1
    assert "shorter transition" in hint.reason

    skipped = _edit(
        project,
        tmp_path,
        component,
        instance="short-handle-strict",
        selection={"tracks": ["V1"]},
        params={"allow_shorter": False},
        action="apply",
    )
    strict_meta = skipped.instance.metadata
    assert skipped.proposal.operations == ()
    assert strict_meta["applied_count"] == 0
    assert strict_meta["fallback"] is True
    assert skipped.project.sequence("main").tracks[0].clips[1].transition is None
    strict_hint = next(item for item in skipped.proposal.hints if item.kind == "fallback")
    assert "frames=1" in strict_hint.reason
    assert strict_hint.details["suggested_frames"] == 1


@pytest.mark.parametrize("component", sorted(TRANSITION_COMPONENTS))
def test_transition_no_cut_and_protected_range_fallbacks(component, tmp_path):
    project = _two_clip_project()
    doc = project.model_dump(mode="json")
    doc["sequences"][0]["tracks"][0]["clips"] = doc["sequences"][0]["tracks"][0][
        "clips"
    ][:1]
    no_cut_project = Project.model_validate(doc)
    no_cut = _edit(
        no_cut_project,
        tmp_path,
        component,
        instance="no-cuts",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    assert no_cut.proposal.operations == ()
    assert no_cut.proposal.generated == ()
    assert no_cut.instance.metadata["cut_count"] == 0
    assert no_cut.instance.metadata["applied_count"] == 0
    assert no_cut.instance.metadata["fallback"] is False
    assert no_cut.project.sequence("main") == no_cut_project.sequence("main")
    assert no_cut.project.assets == no_cut_project.assets
    no_cut_hint = next(
        item for item in no_cut.proposal.hints if item.kind == "fallback"
    )
    assert "No adjacent supported cuts" in no_cut_hint.reason

    protected_doc = _two_clip_project().model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "keep", "span": {"start": 21, "end": 30}, "tracks": ["V1"]}
    ]
    protected_project = Project.model_validate(protected_doc)
    protected = _edit(
        protected_project,
        tmp_path,
        component,
        instance="protected",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    assert protected.proposal.operations == ()
    assert protected.instance.metadata["cut_count"] == 1
    assert protected.instance.metadata["applied_count"] == 0
    assert protected.instance.metadata["fallback"] is True
    assert protected.instance.metadata["cuts"][0]["fallback"] is True
    assert protected.project.sequence("main") == protected_project.sequence("main")
    assert protected.project.assets == protected_project.assets
    protected_hint = next(
        item for item in protected.proposal.hints if item.kind == "fallback"
    )
    assert "protected range keep" in protected_hint.reason

    unrelated_doc = _two_clip_project().model_dump(mode="json")
    unrelated_doc["sequences"][0]["tracks"].append(
        {
            "id": "V2",
            "kind": "video",
            "clips": [
                {"id": "other", "asset": "a", "span": {"start": 0, "end": 48}}
            ],
        }
    )
    unrelated_doc["sequences"][0]["protected"] = [
        {"id": "other-layer", "span": {"start": 21, "end": 30}, "tracks": ["V2"]}
    ]
    unrelated = _edit(
        Project.model_validate(unrelated_doc),
        tmp_path,
        component,
        instance="unrelated-protected",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    assert unrelated.instance.metadata["applied_count"] == 1
    assert unrelated.instance.metadata["fallback"] is False


def test_foreground_occlusion_generated_example_geometry_update_and_delete(tmp_path):
    data, project = _example(
        "transitions/foreground_occlusion/examples/hidden_cut.json"
    )
    plan = _apply(data, project, tmp_path)
    metadata = plan.instance.metadata
    assert [operation.op for operation in plan.proposal.operations] == [
        "register",
        "track",
        "place",
    ]
    assert metadata["track"] == "Occlusion"
    assert metadata["track_created"] is True
    assert metadata["foreground_source"] == "generated"
    assert metadata["generated_foreground"] is True
    assert metadata["clip_ids"] == ["occl-main-occ-1"]
    card_asset = plan.project.asset("occl-main-occluder")
    assert card_asset.kind == "card"
    assert card_asset.card.fill == "#111111"
    assert card_asset.card.box == (0.0, 0.0, 1.0, 1.0)
    assert "video" in card_asset.streams
    track = _track(plan.project.sequence("main"), "Occlusion")
    assert len(track.clips) == 1
    clip = track.clips[0]
    assert clip.id == "occl-main-occ-1"
    assert clip.asset == "occl-main-occluder"
    assert (clip.span.start, clip.span.end) == (19, 29)
    assert clip.source_in == Fraction(0)
    assert clip.picture.fit == "cover"
    assert clip.picture.x == -0.5
    assert clip.picture.y == 0.5
    assert clip.picture.scale == 1.0
    assert [key.channel for key in clip.picture.keys] == ["x", "x", "x", "x"]
    assert [key.frame for key in clip.picture.keys] == [0, 4, 5, 9]
    assert [key.value for key in clip.picture.keys] == [-0.5, 0.5, 0.5, 1.5]
    assert [key.ease for key in clip.picture.keys] == [
        "in-out",
        "linear",
        "in-out",
        "linear",
    ]
    assert plan.proposal.operations[-1].clip.id == "occl-main-occ-1"
    assert plan.proposal.operations[-1].clip.span.start == 19
    assert {hint.kind for hint in plan.proposal.hints} >= {"inspect"}
    inspect_hint = next(hint for hint in plan.proposal.hints if hint.kind == "inspect")
    assert "overlay clip" in inspect_hint.reason

    updated = _edit(
        plan.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="update",
        params={
            "color": "#3366CC",
            "hold_frames": 4,
            "lead_frames": 2,
            "tail_frames": 2,
        },
    )
    assert updated.instance.metadata["color"] == "#3366CC"
    assert updated.instance.metadata["hold_frames"] == 4
    assert updated.project.asset("occl-main-occluder").card.fill == "#3366CC"
    updated_track = _track(updated.project.sequence("main"), "Occlusion")
    assert len(updated_track.clips) == 1
    updated_clip = updated_track.clips[0]
    assert updated_clip.id == "occl-main-occ-1"
    assert (updated_clip.span.start, updated_clip.span.end) == (20, 28)
    assert [key.frame for key in updated_clip.picture.keys] == [0, 2, 5, 7]
    assert [key.value for key in updated_clip.picture.keys] == [-0.5, 0.5, 0.5, 1.5]
    assert len(updated.project.sequence("main").tracks) == 2
    assert len(updated.project.assets) == 3

    deleted = _edit(
        plan.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="delete",
    )
    assert deleted.project.components == ()
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert sorted(asset.id for asset in deleted.project.assets) == ["a", "b"]
    assert _track(deleted.project.sequence("main"), "V1").clips[0].id == "left"
    assert any(
        item["path"] == "assets/occl-main-occluder"
        or item["path"].startswith("sequences/main/tracks/Occlusion")
        for item in deleted.report["removed_objects"]
    )

    detached = _edit(
        plan.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="detach",
    )
    assert detached.project.components == ()
    assert len(_track(detached.project.sequence("main"), "Occlusion").clips) == 1
    assert detached.project.asset("occl-main-occluder").kind == "card"


def test_foreground_occlusion_override_reset_and_modified_delete(tmp_path):
    data, project = _example(
        "transitions/foreground_occlusion/examples/hidden_cut.json"
    )
    plan = _apply(data, project, tmp_path)
    clip_path = "sequences/main/tracks/Occlusion/clips/occl-main-occ-1"
    picture_path = f"{clip_path}/picture"
    original_picture = _get(plan.project, picture_path)
    modified_picture = {**original_picture, "opacity": 0.5}
    manual = _manual(plan.project, picture_path, modified_picture)
    assert _track(manual.sequence("main"), "Occlusion").clips[0].picture.opacity == 0.5

    reapply = _edit(
        manual,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="reapply",
    )
    override = next(
        item
        for item in reapply.report["overrides"]
        if item["path"] == picture_path
    )
    assert override["restored"] is True
    assert _track(reapply.project.sequence("main"), "Occlusion").clips[0].picture.opacity == 0.5

    reset = _edit(
        reapply.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="reset",
        reset=(picture_path,),
    )
    reset_clip = _track(reset.project.sequence("main"), "Occlusion").clips[0]
    assert reset_clip.picture.opacity == 1.0
    assert [key.value for key in reset_clip.picture.keys] == [-0.5, 0.5, 0.5, 1.5]

    deleted_modified = _edit(
        manual,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-main",
        action="delete",
    )
    assert deleted_modified.project.components == ()
    assert any(
        item.get("object") == clip_path or item.get("path") == picture_path
        for item in deleted_modified.report["preserved"]
    )


def test_foreground_occlusion_provided_asset_and_cleanup(tmp_path):
    data, project = _example(
        "transitions/foreground_occlusion/examples/provided_asset.json"
    )
    plan = _apply(data, project, tmp_path)
    metadata = plan.instance.metadata
    assert metadata["foreground_source"] == "provided"
    assert metadata["generated_foreground"] is False
    assert metadata["foreground_asset"] == "fg"
    assert [operation.op for operation in plan.proposal.operations] == [
        "track",
        "place",
    ]
    assert sorted(asset.id for asset in plan.project.assets) == ["a", "b", "fg"]
    clip = _track(plan.project.sequence("main"), "Occlusion").clips[0]
    assert clip.asset == "fg"
    assert (clip.span.start, clip.span.end) == (21, 27)

    deleted = _edit(
        plan.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-provided",
        action="delete",
    )
    assert deleted.project.components == ()
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert sorted(asset.id for asset in deleted.project.assets) == ["a", "b", "fg"]

    regenerated = _edit(
        plan.project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occl-provided",
        action="update",
        inputs={"foreground": None},
        params={"color": "#223344"},
    )
    assert regenerated.instance.metadata["foreground_source"] == "generated"
    assert regenerated.instance.metadata["foreground_asset"] == "occl-provided-occluder"
    assert regenerated.project.asset("occl-provided-occluder").card.fill == "#223344"
    assert _track(regenerated.project.sequence("main"), "Occlusion").clips[0].asset == (
        "occl-provided-occluder"
    )


def test_foreground_occlusion_multiple_cuts_overlap_and_occupied_track(tmp_path):
    doc = _two_clip_project().model_dump(mode="json")
    clips = doc["sequences"][0]["tracks"][0]["clips"]
    clips.append(
        {
            "id": "third",
            "asset": "a",
            "span": {"start": 48, "end": 72},
        }
    )
    multiple_project = Project.model_validate(doc)
    multiple = _edit(
        multiple_project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="multi",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    meta = multiple.instance.metadata
    assert meta["cut_count"] == 2
    assert meta["applied_count"] == 2
    assert meta["fallback"] is False
    assert meta["clip_ids"] == ["multi-occ-1", "multi-occ-2"]
    track = _track(multiple.project.sequence("main"), "Occlusion")
    assert [(clip.id, clip.span.start, clip.span.end) for clip in track.clips] == [
        ("multi-occ-1", 19, 29),
        ("multi-occ-2", 43, 53),
    ]

    overlap_doc = _two_clip_project().model_dump(mode="json")
    overlap_doc["sequences"][0]["tracks"][0]["clips"] = [
        {"id": "left", "asset": "a", "span": {"start": 0, "end": 24}},
        {"id": "mid", "asset": "b", "span": {"start": 24, "end": 30}},
        {"id": "right", "asset": "a", "span": {"start": 30, "end": 48}},
    ]
    overlap = _edit(
        Project.model_validate(overlap_doc),
        tmp_path,
        "transitions.foreground_occlusion",
        instance="overlap",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    overlap_meta = overlap.instance.metadata
    assert overlap_meta["cut_count"] == 2
    assert overlap_meta["applied_count"] == 1
    assert overlap_meta["fallback"] is True
    assert overlap_meta["cuts"][1]["fallback_reason"] == "overlap"
    assert overlap_meta["cuts"][1]["applied"] is False
    assert overlap_meta["clip_ids"] == ["overlap-occ-1"]
    overlap_hint = next(
        item for item in overlap.proposal.hints if item.kind == "fallback"
    )
    assert "overlaps an earlier occlusion sweep" in overlap_hint.reason

    occupied_doc = _two_clip_project().model_dump(mode="json")
    occupied_doc["sequences"][0]["tracks"].append(
        {
            "id": "V2",
            "kind": "video",
            "clips": [
                {"id": "existing", "asset": "a", "span": {"start": 0, "end": 48}}
            ],
        }
    )
    occupied = _edit(
        Project.model_validate(occupied_doc),
        tmp_path,
        "transitions.foreground_occlusion",
        instance="occupied",
        selection={"tracks": ["V1"], "roles": {"overlay": "V2"}},
        action="apply",
    )
    occupied_meta = occupied.instance.metadata
    assert occupied.proposal.operations == ()
    assert occupied_meta["applied_count"] == 0
    assert occupied_meta["fallback"] is True
    assert occupied_meta["cuts"][0]["fallback_reason"] == "track_occupied"
    occupied_hint = next(
        item for item in occupied.proposal.hints if item.kind == "fallback"
    )
    assert "existing clip existing" in occupied_hint.reason


def test_foreground_occlusion_protected_no_cut_and_truncated_windows(tmp_path):
    protected_doc = _two_clip_project().model_dump(mode="json")
    protected_doc["sequences"][0]["protected"] = [
        {"id": "keep", "span": {"start": 22, "end": 26}, "tracks": ["V1"]}
    ]
    protected = _edit(
        Project.model_validate(protected_doc),
        tmp_path,
        "transitions.foreground_occlusion",
        instance="protected",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    assert protected.proposal.operations == ()
    assert protected.proposal.generated == ()
    assert protected.instance.metadata["applied_count"] == 0
    assert protected.instance.metadata["fallback"] is True
    assert protected.instance.metadata["track"] is None
    assert [track.id for track in protected.project.sequence("main").tracks] == ["V1"]
    protected_hint = next(
        item for item in protected.proposal.hints if item.kind == "fallback"
    )
    assert "protected range keep" in protected_hint.reason

    single_doc = _two_clip_project().model_dump(mode="json")
    single_doc["sequences"][0]["tracks"][0]["clips"] = single_doc["sequences"][0][
        "tracks"
    ][0]["clips"][:1]
    single_project = Project.model_validate(single_doc)
    single = _edit(
        single_project,
        tmp_path,
        "transitions.foreground_occlusion",
        instance="single",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    assert single.proposal.operations == ()
    assert single.instance.metadata["cut_count"] == 0
    assert single.instance.metadata["applied_count"] == 0
    assert single.instance.metadata["track"] is None
    assert [track.id for track in single.project.sequence("main").tracks] == ["V1"]
    assert "No adjacent source video cuts" in next(
        item for item in single.proposal.hints if item.kind == "fallback"
    ).reason

    early_doc = _two_clip_project().model_dump(mode="json")
    early_doc["sequences"][0]["tracks"][0]["clips"] = [
        {"id": "head", "asset": "a", "span": {"start": 0, "end": 3}},
        {"id": "tail", "asset": "b", "span": {"start": 3, "end": 27}},
    ]
    early = _edit(
        Project.model_validate(early_doc),
        tmp_path,
        "transitions.foreground_occlusion",
        instance="early",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    early_meta = early.instance.metadata
    assert early_meta["applied_count"] == 1
    assert early_meta["fallback"] is True
    assert early_meta["cuts"][0]["adjusted"] is True
    assert early_meta["cuts"][0]["window"] == {"start": 0, "end": 8}
    early_clip = _track(early.project.sequence("main"), "Occlusion").clips[0]
    assert (early_clip.span.start, early_clip.span.end) == (0, 8)
    assert [key.frame for key in early_clip.picture.keys] == [0, 2, 3, 7]
    assert early_clip.picture.x == -0.5
    early_hint = next(
        item
        for item in early.proposal.hints
        if "lead-in" in item.reason
    )
    assert early_hint.details["applied_lead"] == 2

    tail_doc = _two_clip_project().model_dump(mode="json")
    tail_doc["sequences"][0]["tracks"][0]["clips"] = [
        {"id": "left", "asset": "a", "span": {"start": 0, "end": 24}},
        {"id": "right", "asset": "b", "span": {"start": 24, "end": 26}},
    ]
    tail = _edit(
        Project.model_validate(tail_doc),
        tmp_path,
        "transitions.foreground_occlusion",
        instance="tail",
        selection={"tracks": ["V1"]},
        action="apply",
    )
    tail_meta = tail.instance.metadata
    assert tail_meta["applied_count"] == 1
    assert tail_meta["fallback"] is True
    assert tail_meta["cuts"][0]["adjusted"] is True
    assert tail_meta["cuts"][0]["window"] == {"start": 19, "end": 26}
    tail_clip = _track(tail.project.sequence("main"), "Occlusion").clips[0]
    assert (tail_clip.span.start, tail_clip.span.end) == (19, 26)
    assert tail_clip.picture.keys[-1].frame == 6
    assert tail_clip.picture.keys[-1].value == 1.5
    tail_hint = next(item for item in tail.proposal.hints if "tail" in item.reason)
    assert tail_hint.details["applied_tail"] == 1


def test_foreground_occlusion_asset_validation_errors(tmp_path):
    data, project = _example(
        "transitions/foreground_occlusion/examples/hidden_cut.json"
    )
    with pytest.raises(ValueError, match="Unknown foreground asset"):
        _apply(data, project, tmp_path, inputs={"foreground": "missing"})
    with pytest.raises(ValueError, match="must be an asset ID string"):
        _apply(data, project, tmp_path, inputs={"foreground": 42})
    with pytest.raises(ValueError, match="must be an asset ID string"):
        _apply(data, project, tmp_path, inputs={"foreground": "  "})

    audio_doc = project.model_dump(mode="json")
    audio_doc["assets"].append(
        {
            "id": "voice",
            "path": "voice.wav",
            "duration": 1,
            "streams": ["audio"],
        }
    )
    with pytest.raises(ValueError, match="has no video stream"):
        _apply(
            data,
            Project.model_validate(audio_doc),
            tmp_path,
            inputs={"foreground": "voice"},
        )

    short_doc = project.model_dump(mode="json")
    short_doc["assets"].append(
        {
            "id": "short",
            "kind": "media",
            "path": "short.mp4",
            "duration": "1/10",
            "streams": ["video"],
        }
    )
    with pytest.raises(ValueError, match="shorter than the occlusion window"):
        _apply(
            data,
            Project.model_validate(short_doc),
            tmp_path,
            inputs={"foreground": "short"},
        )

    with pytest.raises(ValueError, match="references unknown track"):
        _edit(
            _two_clip_project(),
            tmp_path,
            "transitions.foreground_occlusion",
            instance="empty",
            selection={"tracks": ["V1"], "roles": {"overlay": "V2"}},
            action="apply",
        )
