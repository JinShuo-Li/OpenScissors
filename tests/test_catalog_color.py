import json
import math

import numpy as np
import pytest
from PIL import Image

from openscissors import Asset, Clip, Project, Sequence, Track
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit
from openscissors.effects import Grade, Picture
from openscissors.timing import FrameRange

COLOR_IDS = {
    "color.film_contrast",
    "color.grain",
    "color.halation",
    "color.soft_diffusion",
    "color.backlit_face",
}

EXAMPLE_PATHS = [
    "color/film_contrast/examples/solids.json",
    "color/grain/examples/solids.json",
    "color/halation/examples/solids.json",
    "color/soft_diffusion/examples/solids.json",
    "color/backlit_face/examples/solids.json",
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
    preset=None,
):
    req = data["request"]
    edit = ComponentEdit(
        op="component",
        component=req["component"],
        instance=req.get("instance") if instance is None else instance,
        preset=req.get("preset") if preset is None else preset,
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


def _clip(project, clip_id, seq_id="main"):
    for track in project.sequence(seq_id).tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                return clip
    raise AssertionError(f"Missing clip {clip_id}")


def _prefix(clip_id, track_id="V1", seq_id="main"):
    return f"sequences/{seq_id}/tracks/{track_id}/clips/{clip_id}/picture"


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def _diff_paths(left, right, prefix=""):
    changes = set()
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            sub = f"{prefix}.{key}" if prefix else key
            if key not in left or key not in right:
                changes.add(sub)
            else:
                changes.update(_diff_paths(left[key], right[key], sub))
    elif isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, (a, b) in enumerate(zip(left, right, strict=True)):
            changes.update(_diff_paths(a, b, f"{prefix}.{index}"))
    elif left != right:
        if prefix:
            changes.add(prefix)
    return changes


def test_color_family_packages_are_complete_and_presets_validate():
    registry = Registry()
    for component in sorted(COLOR_IDS):
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.id == component
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.outputs and manifest.project_versions == (1,)
        assert manifest.cost["class"] == "local"
        skill = registry.skill(component)
        assert skill.startswith(f"# {component}\n")
        examples = registry.examples(component)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == component
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
        params_class = registry.load_params_class(component)
        schema = registry.describe(component, ["schema"])["schema"]
        assert "properties" in schema
        assert set(schema["properties"]) == set(params_class.model_fields)
        for name in manifest.presets:
            raw = registry.raw_preset_data(component, name)
            assert raw["version"] == 1 and raw["description"]
            assert set(raw["params"]) == set(params_class.model_fields)
            params_class.model_validate(raw["params"])


@pytest.mark.parametrize("relative", EXAMPLE_PATHS)
def test_color_examples_metadata_and_json_roundtrip(relative, tmp_path):
    data, project = _example(relative)
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    assert plan.proposal.operations
    assert json.loads(json.dumps(plan.instance.metadata)) == plan.instance.metadata
    dumped = plan.project.model_dump(mode="json")
    assert json.loads(plan.project.model_dump_json()) == dumped
    for field in plan.instance.fields:
        assert _get(plan.project, field.path) == field.value


@pytest.mark.parametrize("component", sorted(COLOR_IDS))
def test_color_components_reject_unknown_params(component):
    relative = next(
        path for path in EXAMPLE_PATHS if path.startswith(f"color/{component[6:]}/")
    )
    data, project = _example(relative)
    with pytest.raises(ValueError, match="Invalid parameters"):
        _apply(data, project, ".", params={"unknown_parameter": 1})


def test_film_contrast_composes_curve_exactly_and_validates_monotonic(tmp_path):
    data, base = _example("color/film_contrast/examples/solids.json")
    curve_path = _prefix("grade-clip") + "/grade/curve"
    empty = _manual(base, curve_path, [])
    params = {
        "strength": 0.5,
        "toe_lift": 0.02,
        "shoulder_rolloff": 0.04,
        "saturation": 1.0,
    }
    film_plan = _apply(data, empty, tmp_path, params=params)
    film = [tuple(point) for point in _get(film_plan.project, curve_path)]
    assert len(film) == 5
    film_x = [point[0] for point in film]
    film_y = [point[1] for point in film]
    assert all(a < b for a, b in zip(film_x, film_x[1:], strict=False))
    assert all(a <= b + 1e-6 for a, b in zip(film_y, film_y[1:], strict=False))

    existing = [
        [0.0, 0.0],
        [0.2, 0.15],
        [0.6, 0.7],
        [0.85, 0.9],
        [1.0, 1.0],
    ]
    graded = _manual(base, curve_path, existing)
    composed_plan = _apply(data, graded, tmp_path, params=params)
    composed = [tuple(point) for point in _get(composed_plan.project, curve_path)]
    assert len(composed) > len(existing)
    cx = [point[0] for point in composed]
    cy = [point[1] for point in composed]
    assert all(a < b for a, b in zip(cx, cx[1:], strict=False))
    assert all(a <= b + 1e-6 for a, b in zip(cy, cy[1:], strict=False))
    assert composed_plan.instance.metadata["curve_monotonic"] is True
    grid = np.linspace(0.0, 1.0, 201)
    expected = np.interp(
        np.interp(grid, [p[0] for p in existing], [p[1] for p in existing]),
        film_x,
        film_y,
    )
    actual = np.interp(grid, cx, cy)
    assert float(np.max(np.abs(actual - expected))) < 2e-5
    assert _get(composed_plan.project, _prefix("grade-clip") + "/grade/exposure") == 0.1
    assert (
        _get(composed_plan.project, _prefix("grade-clip") + "/grade/temperature")
        == 0.04
    )

    weird = [
        [0.0, 0.0],
        [0.3, 0.8],
        [0.6, 0.1],
        [1.0, 1.0],
    ]
    weird_project = _manual(base, curve_path, weird)
    weird_plan = _apply(data, weird_project, tmp_path, params=params)
    weird_curve = [tuple(point) for point in _get(weird_plan.project, curve_path)]
    assert weird_plan.instance.metadata["curve_monotonic"] is False
    assert any(hint.kind == "review" for hint in weird_plan.proposal.hints)
    expected_weird = np.interp(
        np.interp(grid, [p[0] for p in weird], [p[1] for p in weird]),
        film_x,
        film_y,
    )
    actual_weird = np.interp(
        grid,
        [point[0] for point in weird_curve],
        [point[1] for point in weird_curve],
    )
    assert float(np.max(np.abs(actual_weird - expected_weird))) < 2e-5

    with pytest.raises(ValueError, match="strictly increasing"):
        Grade(curve=((0.0, 0.0), (0.5, 0.5), (0.5, 0.8)))
    with pytest.raises(ValueError, match="Invalid parameters"):
        _apply(data, base, tmp_path, params={"strength": 1.2})
    registry = Registry()
    params_class = registry.load_params_class("color.film_contrast")
    with pytest.raises(ValueError):
        params_class.model_validate({"strength": -0.1})
    with pytest.raises(ValueError):
        params_class.model_validate({"toe_lift": 0.3})
    with pytest.raises(ValueError):
        params_class.model_validate({"shoulder_rolloff": 0.3})


def test_film_contrast_ownership_override_reset_delete_and_update(tmp_path):
    data, base = _example("color/film_contrast/examples/solids.json")
    curve_path = _prefix("grade-clip") + "/grade/curve"
    saturation_path = _prefix("grade-clip") + "/grade/saturation"
    exposure_path = _prefix("grade-clip") + "/grade/exposure"
    temperature_path = _prefix("grade-clip") + "/grade/temperature"
    opacity_path = _prefix("grade-clip") + "/opacity"
    original_curve = _get(base, curve_path)
    plan = _apply(data, base, tmp_path, params={"saturation": 1.2})
    assert _get(plan.project, saturation_path) == 1.2
    assert _get(plan.project, curve_path) == plan.instance.metadata["targets"][0]["curve"]
    owned = {field.path for field in plan.instance.fields}
    assert {curve_path, saturation_path} <= owned
    assert _get(plan.project, exposure_path) == 0.1
    assert _get(plan.project, temperature_path) == 0.04
    assert _get(plan.project, opacity_path) == 0.95
    generated_curve = _get(plan.project, curve_path)

    manual_curve = [[0.0, 0.0], [1.0, 1.0]]
    manual = _manual(plan.project, curve_path, manual_curve)
    reapply = _edit(
        manual,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="reapply",
    )
    assert any(item["path"] == curve_path for item in reapply.report["overrides"])
    assert _get(reapply.project, curve_path) == manual_curve
    reset = _edit(
        reapply.project,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="reset",
        reset=(curve_path,),
    )
    assert curve_path in reset.report["reset"]
    assert _get(reset.project, curve_path) == generated_curve

    manual_sat = _manual(plan.project, saturation_path, 0.5)
    reapply_sat = _edit(
        manual_sat,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="reapply",
    )
    assert any(
        item["path"] == saturation_path for item in reapply_sat.report["overrides"]
    )
    assert _get(reapply_sat.project, saturation_path) == 0.5
    reset_sat = _edit(
        reapply_sat.project,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="reset",
        reset=(saturation_path,),
    )
    assert _get(reset_sat.project, saturation_path) == 1.2

    edited_unowned = _manual(reset.project, temperature_path, 0.12)
    deleted = _edit(
        edited_unowned,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="delete",
    )
    assert _get(deleted.project, curve_path) == original_curve
    assert _get(deleted.project, saturation_path) == 1.0
    assert _get(deleted.project, exposure_path) == 0.1
    assert _get(deleted.project, temperature_path) == 0.12
    assert _get(deleted.project, opacity_path) == 0.95
    assert deleted.project.components == ()

    first = _apply(data, base, tmp_path)
    update_params = {
        "strength": 0.9,
        "toe_lift": 0.0,
        "shoulder_rolloff": 0.0,
        "saturation": 1.3,
    }
    updated = _edit(
        first.project,
        tmp_path,
        "color.film_contrast",
        instance="film-grade",
        action="update",
        params=update_params,
    )
    fresh = _apply(data, base, tmp_path, params=update_params)
    assert _get(updated.project, curve_path) == _get(fresh.project, curve_path)
    assert _get(updated.project, saturation_path) == 1.3
    assert _get(updated.project, saturation_path) == _get(fresh.project, saturation_path)
    assert updated.instance.metadata["curve_point_count"] == fresh.instance.metadata[
        "curve_point_count"
    ]


def test_grain_deterministic_seeds_renderer_and_ownership(tmp_path):
    from openscissors.composite import _optical

    data, base = _example("color/grain/examples/solids.json")
    grain_path_a = _prefix("grain-a") + "/grain"
    seed_path_a = _prefix("grain-a") + "/grain_seed"
    grain_path_b = _prefix("grain-b") + "/grain"
    seed_path_b = _prefix("grain-b") + "/grain_seed"
    opacity_path_a = _prefix("grain-a") + "/opacity"
    contrast_path_a = _prefix("grain-a") + "/grade/contrast"
    prepared = _manual(base, opacity_path_a, 0.85)
    prepared = _manual(prepared, contrast_path_a, 1.2)
    plan = _apply(data, prepared, tmp_path)
    assert _get(plan.project, grain_path_a) == 0.06
    assert _get(plan.project, grain_path_b) == 0.06
    assert _get(plan.project, seed_path_a) == 11
    assert _get(plan.project, seed_path_b) == 104740
    assert _get(plan.project, opacity_path_a) == 0.85
    assert _get(plan.project, contrast_path_a) == 1.2
    owned = {field.path for field in plan.instance.fields}
    assert {
        grain_path_a,
        seed_path_a,
        grain_path_b,
        seed_path_b,
    } <= owned
    assert plan.instance.metadata["seeds"] == {"grain-a": 11, "grain-b": 104740}
    assert len(plan.proposal.operations) == 2

    again = _apply(data, prepared, tmp_path)
    assert _clip(again.project, "grain-a").picture == _clip(
        plan.project, "grain-a"
    ).picture
    assert _clip(again.project, "grain-b").picture == _clip(
        plan.project, "grain-b"
    ).picture

    frame = np.full((24, 24, 3), 90, dtype=np.uint8)
    picture = Picture(grain=0.06, grain_seed=11)
    first = _optical(frame, picture, 0)
    second = _optical(frame, picture, 0)
    later = _optical(frame, picture, 1)
    assert np.array_equal(first, second)
    assert not np.array_equal(first, later)

    manual = _manual(plan.project, seed_path_a, 123)
    reapply = _edit(manual, tmp_path, "color.grain", instance="grain-main", action="reapply")
    assert any(item["path"] == seed_path_a for item in reapply.report["overrides"])
    assert _get(reapply.project, seed_path_a) == 123
    assert _get(reapply.project, seed_path_b) == 104740
    reset = _edit(
        reapply.project,
        tmp_path,
        "color.grain",
        instance="grain-main",
        action="reset",
        reset=(seed_path_a,),
    )
    assert _get(reset.project, seed_path_a) == 11

    updated = _edit(
        plan.project,
        tmp_path,
        "color.grain",
        instance="grain-main",
        action="update",
        params={"amount": 0.12, "seed": 9},
    )
    assert _get(updated.project, grain_path_a) == 0.12
    assert _get(updated.project, seed_path_a) == 9
    assert _get(updated.project, seed_path_b) == 104738
    max_seed = _edit(
        plan.project,
        tmp_path,
        "color.grain",
        instance="grain-main",
        action="update",
        params={"seed": 2147483647},
    )
    assert _get(max_seed.project, seed_path_a) == 2147483647
    assert _get(max_seed.project, seed_path_b) == 104729

    deleted = _edit(
        reset.project,
        tmp_path,
        "color.grain",
        instance="grain-main",
        action="delete",
    )
    assert _get(deleted.project, grain_path_a) == 0
    assert _get(deleted.project, seed_path_a) == 0
    assert _get(deleted.project, grain_path_b) == 0
    assert _get(deleted.project, seed_path_b) == 0
    assert _get(deleted.project, opacity_path_a) == 0.85
    assert _get(deleted.project, contrast_path_a) == 1.2

    conflict_grain = _manual(base, grain_path_a, 0.03)
    with pytest.raises(ValueError, match="not owned by this component"):
        _apply(data, conflict_grain, tmp_path)
    conflict_seed = _manual(base, seed_path_a, 5)
    with pytest.raises(ValueError, match="not owned by this component"):
        _apply(data, conflict_seed, tmp_path)
    for invalid in (
        {"amount": 0.0},
        {"amount": 0.6},
        {"seed": -1},
        {"seed": 2147483648},
        {"seed": 1.5},
    ):
        with pytest.raises(ValueError, match="Invalid parameters"):
            _apply(data, base, tmp_path, params=invalid)


@pytest.mark.parametrize(
    "component,relative,owned_specs,update_params,conflicts,invalid_params",
    [
        (
            "color.halation",
            "color/halation/examples/solids.json",
            [
                ("halation", 0.35, 0.0),
                ("halation_threshold", 0.72, 0.75),
                ("halation_radius", 0.05, 0.012),
            ],
            {"amount": 0.5, "threshold": 0.66, "radius": 0.07},
            [
                ("halation", 0.1),
                ("halation_threshold", 0.8),
                ("halation_radius", 0.03),
            ],
            [
                {"amount": 0.0},
                {"amount": 1.1},
                {"threshold": -0.1},
                {"threshold": 1.1},
                {"radius": 0.0},
                {"radius": 0.3},
            ],
        ),
        (
            "color.soft_diffusion",
            "color/soft_diffusion/examples/solids.json",
            [
                ("diffusion", 0.35, 0.0),
                ("diffusion_radius", 0.035, 0.015),
            ],
            {"amount": 0.6, "radius": 0.08},
            [
                ("diffusion", 0.1),
                ("diffusion_radius", 0.03),
            ],
            [
                {"amount": 0.0},
                {"amount": 1.1},
                {"radius": 0.0},
                {"radius": 0.3},
            ],
        ),
    ],
)
def test_halation_and_soft_diffusion_ownership_conflicts_and_validation(
    component,
    relative,
    owned_specs,
    update_params,
    conflicts,
    invalid_params,
    tmp_path,
):
    data, base = _example(relative)
    clip_id = next(iter(data["request"]["selection"]["clips"]))
    prefix = _prefix(clip_id)
    instance = data["request"]["instance"]
    before_picture = _clip(base, clip_id).picture
    plan = _apply(data, base, tmp_path)
    after_picture = _clip(plan.project, clip_id).picture
    for path in (
        "x",
        "y",
        "scale",
        "rotation",
        "fit",
        "blend",
        "blur",
        "corner_radius",
        "grade",
    ):
        assert getattr(after_picture, path) == getattr(before_picture, path)
    owned_paths = {field.path for field in plan.instance.fields}
    for field_name, generated, original in owned_specs:
        path = f"{prefix}/{field_name}"
        assert _get(base, path) == original
        assert _get(plan.project, path) == generated
        assert path in owned_paths

    name = owned_specs[0][0]
    override_value = 0.2
    override_path = f"{prefix}/{name}"
    manual = _manual(plan.project, override_path, override_value)
    reapply = _edit(manual, tmp_path, component, instance=instance, action="reapply")
    assert any(item["path"] == override_path for item in reapply.report["overrides"])
    assert _get(reapply.project, override_path) == override_value
    reset = _edit(
        reapply.project,
        tmp_path,
        component,
        instance=instance,
        action="reset",
        reset=(override_path,),
    )
    assert _get(reset.project, override_path) == owned_specs[0][1]

    updated = _edit(
        plan.project,
        tmp_path,
        component,
        instance=instance,
        action="update",
        params=update_params,
    )
    for field_name, _generated, _original in owned_specs:
        assert _get(updated.project, f"{prefix}/{field_name}") == updated.instance.metadata[
            "amount"
            if field_name in ("halation", "diffusion")
            else "threshold"
            if field_name == "halation_threshold"
            else "radius"
        ]

    deleted = _edit(
        reset.project,
        tmp_path,
        component,
        instance=instance,
        action="delete",
    )
    for field_name, _generated, original in owned_specs:
        assert _get(deleted.project, f"{prefix}/{field_name}") == original
    assert _get(deleted.project, f"{prefix}/opacity") == before_picture.opacity
    assert deleted.project.components == ()

    for field_name, conflict_value in conflicts:
        conflict = _manual(base, f"{prefix}/{field_name}", conflict_value)
        with pytest.raises(ValueError, match="unowned"):
            _apply(data, conflict, tmp_path)
    for bad in invalid_params:
        with pytest.raises(ValueError, match="Invalid parameters"):
            _apply(data, base, tmp_path, params=bad)


def _multi_target_project():
    asset = Asset(id="solid-all", kind="solid", solid="#808080")
    picture_one = Picture(
        x=0.4,
        y=0.45,
        opacity=0.8,
        rotation=2,
        corner_radius=0.05,
        blur=0.02,
        grade=Grade(contrast=1.2, exposure=0.1, temperature=0.05),
    )
    picture_two = Picture(
        scale=1.1,
        opacity=0.75,
        fit="cover",
        grade=Grade(saturation=0.9, exposure=-0.05),
    )
    picture_three = Picture(opacity=0.65, rotation=-3)
    clips_v1 = [
        Clip(
            id="clip-one",
            asset=asset.id,
            span=FrameRange(start=0, end=12),
            picture=picture_one,
        ),
        Clip(
            id="clip-two",
            asset=asset.id,
            span=FrameRange(start=12, end=24),
            picture=picture_two,
        ),
    ]
    clips_v2 = [
        Clip(
            id="clip-three",
            asset=asset.id,
            span=FrameRange(start=0, end=12),
            picture=picture_three,
        )
    ]
    return Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                width=64,
                height=48,
                tracks=[
                    Track(id="V1", kind="video", clips=tuple(clips_v1)),
                    Track(id="V2", kind="video", clips=tuple(clips_v2)),
                ],
            )
        ],
    )


@pytest.mark.parametrize(
    "component,allowed_changes",
    [
        ("color.film_contrast", {"grade.curve"}),
        ("color.grain", {"grain", "grain_seed"}),
        ("color.halation", {"halation", "halation_threshold", "halation_radius"}),
        ("color.soft_diffusion", {"diffusion", "diffusion_radius"}),
    ],
)
def test_color_multi_target_role_inputs_and_picture_preservation(
    component, allowed_changes, tmp_path
):
    project = _multi_target_project()
    originals = {
        clip.id: clip.picture.model_dump(mode="json")
        for track in project.sequence("main").tracks
        for clip in track.clips
    }
    role_plan = _edit(
        project,
        tmp_path,
        component,
        instance="multi-role",
        selection={"sequence": "main", "roles": {"target": "V1"}},
    )
    assert role_plan.instance.metadata["target_count"] == 2
    assert role_plan.instance.metadata["clip_ids"] == ["clip-one", "clip-two"]
    for clip_id in ("clip-one", "clip-two"):
        changed = _diff_paths(
            originals[clip_id],
            _clip(role_plan.project, clip_id).picture.model_dump(mode="json"),
        )
        assert changed
        assert changed <= allowed_changes
    assert (
        _clip(role_plan.project, "clip-three").picture.model_dump(mode="json")
        == originals["clip-three"]
    )
    assert _clip(role_plan.project, "clip-one").picture.opacity == 0.8
    assert _clip(role_plan.project, "clip-two").picture.fit == "cover"

    input_plan = _edit(
        project,
        tmp_path,
        component,
        instance="multi-input",
        inputs={"targets": ["clip-three", "clip-one"]},
        selection={"sequence": "main", "clips": ["clip-one", "clip-two", "clip-three"]},
    )
    assert input_plan.instance.metadata["clip_ids"] == ["clip-one", "clip-three"]
    assert _clip(input_plan.project, "clip-two").picture.model_dump(
        mode="json"
    ) == originals["clip-two"]

    ranged = _edit(
        project,
        tmp_path,
        component,
        instance="multi-range",
        selection={
            "sequence": "main",
            "roles": {"target": "V1"},
            "range": {"start": 0, "end": 6},
        },
    )
    assert ranged.instance.metadata["clip_ids"] == ["clip-one"]


def test_backlit_face_example_mask_correction_and_crop_mapping(tmp_path):
    data, base = _example("color/backlit_face/examples/solids.json")
    prefix = _prefix("face-clip")
    plan = _apply(data, base, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    stats = metadata["stats"]
    assert stats["subject_luma"] == 0.16
    assert stats["background_luma"] == 0.74
    assert stats["gap"] == 0.58
    assert stats["desired_luma"] == 0.537
    assert stats["ratio"] == 3.35625
    correction = metadata["correction"]
    stops = math.log2(3.35625)
    assert correction["total_stops"] == round(stops, 6)
    assert correction["exposure_stops"] == round(stops * 0.4, 6)
    assert correction["gamma_steps"] == round(stops * 0.6, 6)
    assert correction["gamma_factor"] == round(2 ** (stops * 0.6), 6)
    assert correction["exposure"] == round(stops * 0.4, 6)
    assert correction["gamma"] == [round(2 ** (stops * 0.6), 6)] * 3
    assert correction["exposure_clamped"] is False
    assert correction["stops_clamped"] is False
    mask = _clip(plan.project, "face-clip").picture.mask
    assert mask is not None
    assert mask.shape == "ellipse"
    assert mask.action == "grade"
    assert mask.invert is False
    assert mask.x == 0.5
    assert mask.y == 0.4
    assert mask.width == 0.3
    assert mask.height == 0.4
    assert mask.feather == 0.25
    assert _clip(plan.project, "face-clip").picture.opacity == 0.9
    grade = _clip(plan.project, "face-clip").picture.grade
    assert grade.exposure == correction["exposure"]
    assert list(grade.gamma) == correction["gamma"]
    assert grade.contrast == 1.0
    assert grade.temperature == 0.0
    owned = {field.path for field in plan.instance.fields}
    assert {
        prefix + "/mask",
        prefix + "/grade/exposure",
        prefix + "/grade/gamma",
    } <= owned
    assert metadata["provided_analysis_input"] == {
        "subject_luma": 0.16,
        "background_luma": 0.74,
    }
    assert metadata["subject_region_input"] == [0.35, 0.2, 0.3, 0.4]
    assert any(hint.kind == "inspect" for hint in plan.proposal.hints)

    crop_path = prefix + "/crop"
    cropped = _manual(base, crop_path, [0.25, 0.0, 1.0, 1.0])
    crop_plan = _apply(data, cropped, tmp_path)
    crop_mask = _clip(crop_plan.project, "face-clip").picture.mask
    assert crop_mask.x == 0.333333
    assert crop_mask.y == 0.4
    assert crop_mask.width == 0.4
    assert crop_mask.height == 0.4
    assert _get(crop_plan.project, crop_path) == [0.25, 0.0, 1.0, 1.0]


def test_backlit_face_ownership_override_reset_delete_and_update(tmp_path):
    data, base = _example("color/backlit_face/examples/solids.json")
    prefix = _prefix("face-clip")
    exposure_path = prefix + "/grade/exposure"
    gamma_path = prefix + "/grade/gamma"
    mask_path = prefix + "/mask"
    blur_path = prefix + "/blur"
    prepared = _manual(base, blur_path, 0.02)
    plan = _apply(data, prepared, tmp_path)
    generated_exposure = _get(plan.project, exposure_path)
    generated_gamma = _get(plan.project, gamma_path)
    assert generated_exposure == plan.instance.metadata["correction"]["exposure"]
    assert generated_gamma == [plan.instance.metadata["correction"]["gamma_factor"]] * 3
    assert _get(plan.project, blur_path) == 0.02

    manual = _manual(plan.project, exposure_path, 1.25)
    reapply = _edit(
        manual,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="reapply",
    )
    assert any(
        item["path"] == exposure_path for item in reapply.report["overrides"]
    )
    assert _get(reapply.project, exposure_path) == 1.25
    assert _get(reapply.project, gamma_path) == generated_gamma
    assert reapply.instance.metadata["method"] == "local_mask"
    assert reapply.instance.metadata["measurement"] == "provided_analysis"
    assert _get(reapply.project, blur_path) == 0.02

    reset = _edit(
        reapply.project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="reset",
        reset=(exposure_path,),
    )
    assert exposure_path in reset.report["reset"]
    assert _get(reset.project, exposure_path) == generated_exposure

    gamma_only = _edit(
        reset.project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="update",
        params={"gamma_weight": 1.0},
    )
    assert _get(gamma_only.project, exposure_path) == 0.0
    assert _get(gamma_only.project, gamma_path)[0] > generated_gamma[0]
    assert gamma_only.instance.metadata["correction"]["exposure_stops"] == 0.0
    assert gamma_only.instance.metadata["measurement"] == "provided_analysis"

    exposure_only = _edit(
        gamma_only.project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="update",
        params={"gamma_weight": 0.0},
    )
    assert _get(exposure_only.project, gamma_path) == [1.0, 1.0, 1.0]
    assert _get(exposure_only.project, exposure_path) > 0.0
    assert exposure_only.instance.metadata["correction"]["gamma_steps"] == 0.0

    deleted = _edit(
        reset.project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="delete",
    )
    assert _get(deleted.project, exposure_path) == 0.0
    assert _get(deleted.project, gamma_path) == [1.0, 1.0, 1.0]
    assert _get(deleted.project, mask_path) is None
    assert _get(deleted.project, blur_path) == 0.02
    assert _get(deleted.project, prefix + "/opacity") == 0.9
    assert deleted.project.components == ()

    manual_mask = {
        "shape": "rectangle",
        "x": 0.2,
        "y": 0.2,
        "width": 0.1,
        "height": 0.1,
        "feather": 0.0,
        "invert": False,
        "action": "grade",
        "radius": 12,
    }
    overridden_mask_project = _manual(plan.project, mask_path, manual_mask)
    mask_reapply = _edit(
        overridden_mask_project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="reapply",
    )
    assert _get(mask_reapply.project, mask_path) == manual_mask
    assert mask_reapply.instance.metadata["method"] == "existing_grade_mask"
    assert mask_reapply.instance.metadata["fallback"] is True
    assert mask_reapply.instance.metadata["fallback_reason"] == "mask_override"


def test_backlit_face_samples_synthetic_image_frames(tmp_path):
    image_path = tmp_path / "face.png"
    image = Image.new("RGB", (64, 64), (220, 212, 198))
    for y in range(16, 48):
        for x in range(16, 48):
            image.putpixel((x, y), (55, 45, 35))
    image.save(image_path)
    asset = Asset(id="face-image", kind="image", path="face.png")
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                width=64,
                height=64,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="face-frame-clip",
                                asset="face-image",
                                span=FrameRange(start=0, end=4),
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
        "color.backlit_face",
        instance="backlit-image",
        selection={"sequence": "main", "clips": ["face-frame-clip"]},
        params={"subject_box": [0.25, 0.25, 0.5, 0.5], "sample_frames": 2},
    )
    metadata = plan.instance.metadata
    assert metadata["method"] == "local_mask"
    assert metadata["measurement"] == "sampled_frames"
    assert metadata["applied_count"] == 1
    assert metadata["fallback"] is False
    target = metadata["targets"][0]
    assert target["frames"] == [0, 3]
    assert target["input_transform"]["kind"] == "image"
    assert target["input_transform"]["width"] == 64
    assert target["input_transform"]["height"] == 64
    stats = metadata["stats"]
    assert stats["subject_luma"] < 0.25
    assert stats["background_luma"] > 0.75
    assert stats["gap"] > 0.5
    assert stats["subject_pixels"] == 32 * 32 * 2
    clip = _clip(plan.project, "face-frame-clip")
    assert clip.picture.mask is not None
    assert clip.picture.mask.action == "grade"
    assert clip.picture.grade.exposure > 0
    assert min(clip.picture.grade.gamma) > 1


def test_backlit_face_fallbacks_existing_masks_and_global_grade(tmp_path):
    data, base = _example("color/backlit_face/examples/solids.json")
    prefix = _prefix("face-clip")
    clip_id = "face-clip"
    valid_inputs = {
        "analysis": {"subject_luma": 0.16, "background_luma": 0.74},
        "subject_region": [0.35, 0.2, 0.3, 0.4],
    }

    no_backlight = _apply(
        data,
        base,
        tmp_path,
        inputs={"analysis": {"subject_luma": 0.5, "background_luma": 0.55}},
    )
    assert no_backlight.proposal.operations == ()
    assert no_backlight.instance.metadata["method"] == "none"
    assert no_backlight.instance.metadata["applied_count"] == 0
    assert no_backlight.instance.metadata["reason"] == "no_backlight"
    assert no_backlight.instance.metadata["fallback"] is True
    assert no_backlight.instance.metadata["stats"]["gap"] == 0.05
    assert no_backlight.instance.metadata["mask_created"] is False
    assert any(
        hint.kind == "fallback" and hint.fallback and "not backlit" in hint.reason
        for hint in no_backlight.proposal.hints
    )
    assert _clip(no_backlight.project, clip_id).picture == _clip(
        base, clip_id
    ).picture

    media_asset = Asset(
        id="missing-video",
        kind="media",
        path="missing.mp4",
        duration=1,
        streams=("video",),
    )
    media_project = Project(
        assets=[media_asset],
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
                                id="media-clip",
                                asset="missing-video",
                                span=FrameRange(start=0, end=12),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    media_plan = _edit(
        media_project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-media",
        selection={"sequence": "main", "clips": ["media-clip"]},
        params={"sample_frames": 1},
    )
    assert media_plan.proposal.operations == ()
    assert media_plan.instance.metadata["method"] == "none"
    assert media_plan.instance.metadata["reason"] == "media_unavailable"
    assert media_plan.instance.metadata["fallback"] is True
    assert media_plan.instance.metadata["error"]
    assert media_plan.proposal.tasks
    assert media_plan.proposal.tasks[0].provider == "raw-frame-statistics"
    assert media_plan.proposal.tasks[0].asset == "missing-video"
    assert any(
        hint.kind == "fallback" and hint.fallback
        for hint in media_plan.proposal.hints
    )
    assert _clip(media_plan.project, "media-clip").picture == _clip(
        media_project, "media-clip"
    ).picture

    for action in ("clip", "blur"):
        mask_doc = {
            "shape": "ellipse",
            "x": 0.4,
            "y": 0.4,
            "width": 0.2,
            "height": 0.2,
            "feather": 0.1,
            "invert": False,
            "action": action,
            "radius": 18,
        }
        existing_mask_project = _manual(base, prefix + "/mask", mask_doc)
        preserved = _apply(data, existing_mask_project, tmp_path, inputs=valid_inputs)
        assert preserved.instance.metadata["method"] == "global_existing_mask"
        assert preserved.instance.metadata["fallback"] is True
        assert preserved.instance.metadata["fallback_reason"] == "existing_mask_preserved"
        assert preserved.instance.metadata["mask_created"] is False
        assert preserved.instance.metadata["applied_count"] == 1
        assert _get(preserved.project, prefix + "/mask") == mask_doc
        assert _get(preserved.project, prefix + "/grade/exposure") > 0
        assert _get(preserved.project, prefix + "/grade/gamma")[0] > 1
        assert any(
            hint.kind == "fallback" and hint.fallback
            for hint in preserved.proposal.hints
        )
        owned = {field.path for field in preserved.instance.fields}
        assert prefix + "/mask" not in owned

    grade_mask_doc = {
        "shape": "ellipse",
        "x": 0.4,
        "y": 0.4,
        "width": 0.2,
        "height": 0.2,
        "feather": 0.1,
        "invert": False,
        "action": "grade",
        "radius": 12,
    }
    conflict_project = _manual(base, prefix + "/mask", grade_mask_doc)
    conflict = _apply(data, conflict_project, tmp_path, inputs=valid_inputs)
    assert conflict.proposal.operations == ()
    assert conflict.instance.metadata["method"] == "none"
    assert conflict.instance.metadata["reason"] == "existing_grade_mask_conflict"
    assert conflict.instance.metadata["fallback"] is True
    assert _clip(conflict.project, clip_id).picture == _clip(
        conflict_project, clip_id
    ).picture
    assert any(
        hint.kind == "fallback" and hint.fallback
        for hint in conflict.proposal.hints
    )

    global_grade_project = _manual(base, prefix + "/grade/exposure", 0.25)
    global_grade_project = _manual(
        global_grade_project, prefix + "/grade/temperature", 0.1
    )
    global_grade_project = _manual(global_grade_project, prefix + "/opacity", 0.8)
    global_grade = _apply(
        data, global_grade_project, tmp_path, inputs=valid_inputs
    )
    assert global_grade.instance.metadata["method"] == "global_existing_grade"
    assert global_grade.instance.metadata["fallback"] is True
    assert global_grade.instance.metadata["fallback_reason"] == "existing_grade_preserved"
    assert global_grade.instance.metadata["mask_created"] is False
    assert _get(global_grade.project, prefix + "/mask") is None
    base_exposure = global_grade.instance.metadata["correction"]["base_exposure"]
    assert base_exposure == 0.25
    new_exposure = _get(global_grade.project, prefix + "/grade/exposure")
    assert new_exposure > 0.25
    assert _get(global_grade.project, prefix + "/grade/temperature") == 0.1
    assert _get(global_grade.project, prefix + "/opacity") == 0.8
    assert any(
        hint.kind == "fallback" and hint.fallback
        for hint in global_grade.proposal.hints
    )

    cleared = _edit(
        _apply(data, base, tmp_path).project,
        tmp_path,
        "color.backlit_face",
        instance="backlit-main",
        action="update",
        inputs={"analysis": None},
    )
    assert cleared.instance.metadata["method"] == "none"
    assert cleared.instance.metadata["reason"] == "no_backlight"
    assert _get(cleared.project, prefix + "/grade/exposure") == 0.0
    assert _get(cleared.project, prefix + "/grade/gamma") == [1.0, 1.0, 1.0]
    assert _get(cleared.project, prefix + "/mask") is None


def test_backlit_face_explicit_failures(tmp_path):
    data, base = _example("color/backlit_face/examples/solids.json")
    invalid_params = [
        {"correction_strength": 0.0},
        {"gamma_weight": 1.5},
        {"target_gap_fraction": 0.0},
        {"target_gap_fraction": 1.2},
        {"max_exposure_stops": 0.0},
        {"min_backlight": -0.1},
        {"feather": 1.2},
        {"background_margin": 0.6},
        {"sample_frames": 0},
        {"subject_box": [0.8, 0.2, 0.3, 0.4]},
        {"subject_box": [0.2, 0.2, 0.0, 0.3]},
    ]
    for params in invalid_params:
        with pytest.raises(ValueError, match="Invalid parameters"):
            _apply(data, base, tmp_path, params=params)

    invalid_inputs = [
        ({"analysis": {"subject_luma": 1.2, "background_luma": 0.5}}, "between 0 and 1"),
        ({"analysis": {"subject_luma": 0.2}}, "requires background_luma"),
        (
            {"analysis": {"subject_luma": 0.2, "background_luma": 0.7, "extra": 1}},
            "Unknown inputs.analysis field",
        ),
        (
            {"analysis": {"subject_luma": True, "background_luma": 0.7}},
            "must be a number",
        ),
        ({"analysis": []}, "must be an object"),
        (
            {
                "analysis": {"subject_luma": 0.2, "background_luma": 0.7},
                "subject_region": [0.9, 0.2, 0.3, 0.4],
            },
            "stay within the frame",
        ),
        (
            {
                "analysis": {"subject_luma": 0.2, "background_luma": 0.7},
                "subject_region": [0.2, 0.2, 0.3, 0.4],
                "region": [0.2, 0.2, 0.3, 0.4],
            },
            "not both",
        ),
    ]
    for inputs, message in invalid_inputs:
        with pytest.raises(ValueError, match=message):
            _apply(data, base, tmp_path, inputs=inputs)

    with pytest.raises(ValueError, match="leaves no background pixels"):
        _apply(
            data,
            base,
            tmp_path,
            inputs={},
            params={
                "subject_box": [0.0, 0.0, 1.0, 1.0],
                "background_margin": 0.1,
                "sample_frames": 1,
            },
        )
