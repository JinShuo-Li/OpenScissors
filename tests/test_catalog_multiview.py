import json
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
from openscissors.edit import ComponentEdit
from openscissors.effects import Key, Mask, Picture

PACKAGES = {
    "multiview.presenter_inset",
    "multiview.side_by_side",
    "multiview.four_up",
    "multiview.detail_magnifier",
    "multiview.comparison_wipe",
    "multiview.data_overlay",
}

EXAMPLES = [
    ("presenter_inset", "corner.json"),
    ("side_by_side", "split.json"),
    ("four_up", "grid.json"),
    ("detail_magnifier", "loupe.json"),
    ("comparison_wipe", "slider.json"),
    ("data_overlay", "score.json"),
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


def _edit(
    project,
    root,
    component,
    *,
    instance=None,
    preset=None,
    selection=None,
    inputs=None,
    params=None,
    action="apply",
    reset=None,
):
    kwargs = {
        "op": "component",
        "component": component,
        "action": action,
        "reset": reset or (),
    }
    if instance is not None:
        kwargs["instance"] = instance
    if preset is not None:
        kwargs["preset"] = preset
    if selection is not None:
        kwargs["selection"] = selection
    if inputs is not None:
        kwargs["inputs"] = inputs
    if params is not None:
        kwargs["params"] = params
    return plan_component(project, root, ComponentEdit(**kwargs))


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


def _assert_roundtrip(plan):
    doc = plan.project.model_dump(mode="json")
    assert doc == json.loads(plan.project.model_dump_json())
    assert Project.model_validate(doc) == plan.project


def _solid(asset_id, color="#336699"):
    return {"id": asset_id, "kind": "solid", "solid": color}


def _project(tracks, *, assets=None, width=64, height=48, fps=24):
    if assets is None:
        names = []
        for track in tracks:
            for clip in track.get("clips", []):
                if clip["asset"] not in names:
                    names.append(clip["asset"])
        palette = ["#CC4444", "#4488CC", "#44AA66", "#CCAA44", "#8844CC", "#44CCCC"]
        assets = [
            _solid(name, palette[index % len(palette)])
            for index, name in enumerate(names)
        ]
    return Project.model_validate(
        {
            "assets": assets,
            "sequences": [
                {
                    "id": "main",
                    "fps": fps,
                    "width": width,
                    "height": height,
                    "tracks": tracks,
                }
            ],
        }
    )


def _track(project, track_id):
    return next(track for track in project.sequence("main").tracks if track.id == track_id)


def _clip(project, track_id, clip_id):
    return next(clip for clip in _track(project, track_id).clips if clip.id == clip_id)


def test_multiview_family_packages_are_complete_and_presets_validate():
    registry = Registry()
    assert PACKAGES <= {manifest.id for manifest in registry.manifests()}
    for component in sorted(PACKAGES):
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.id == component
        assert manifest.version == "1.0.0"
        assert manifest.builder == "build.py"
        assert manifest.params == "params.py"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.selection and manifest.outputs and manifest.presets
        assert manifest.project_versions == (1,)
        assert manifest.cost["class"] == "local"
        assert registry.skill(component).startswith(f"# {component}")
        examples = registry.examples(component)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == component
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
        params_class = registry.load_params_class(component)
        described = registry.describe(component, ["schema"])
        assert "properties" in described["schema"]
        assert set(described["schema"]["properties"]) == set(params_class.model_fields)
        for name in manifest.presets:
            raw = registry.raw_preset_data(component, name)
            assert raw["version"] == 1
            assert raw["description"]
            assert isinstance(raw["params"], dict)
            assert isinstance(raw["tokens"], dict)
            parsed = params_class.model_validate(raw["params"])
            assert parsed.model_dump(mode="json") == params_class.model_validate(
                parsed.model_dump(mode="json")
            ).model_dump(mode="json")


@pytest.mark.parametrize(("package", "filename"), EXAMPLES)
def test_multiview_examples_apply_expected_metadata_and_roundtrip(
    tmp_path, package, filename
):
    data, project = _example(f"multiview/{package}/examples/{filename}")
    before = project.model_dump(mode="json")
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    _assert_roundtrip(plan)
    assert project.model_dump(mode="json") == before
    assert plan.proposal.operations
    assert plan.report["instance"]["metadata"] == plan.instance.metadata
    assert [item.id for item in plan.project.components] == [data["request"]["instance"]]
    assert len(plan.project.components) == 1
    if package != "data_overlay":
        assert not plan.proposal.tasks


def test_presenter_inset_geometry_override_reset_delete_and_overlay_asset(tmp_path):
    project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "host",
                        "asset": "cam",
                        "span": {"start": 0, "end": 48},
                        "picture": {
                            "opacity": 0.8,
                            "keys": [
                                {"channel": "opacity", "frame": 0, "value": 0.8}
                            ],
                        },
                    }
                ],
            }
        ]
    )
    plan = _edit(
        project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-main",
        preset="default",
        selection={"clips": ["host"]},
    )
    metadata = plan.instance.metadata
    assert metadata["mode"] == "transform"
    assert metadata["clip"] == "host"
    assert metadata["box"] == [0.66, 0.64, 0.3, 0.3]
    assert metadata["crop"] == [0.0, 0.0, 1.0, 1.0]
    assert metadata["corners"] == [
        [0.66, 0.64],
        [0.96, 0.64],
        [0.96, 0.94],
        [0.66, 0.94],
    ]
    assert metadata["border_clip"] == "inset-main-border-clip"
    assert metadata["border_asset"] == "inset-main-border-card"
    assert metadata["border_track_created"] is True

    host = _clip(plan.project, "V1", "host")
    assert host.picture.crop == (0.0, 0.0, 1.0, 1.0)
    assert host.picture.corners == (
        (0.66, 0.64),
        (0.96, 0.64),
        (0.96, 0.94),
        (0.66, 0.94),
    )
    assert host.picture.x == 0.81 and host.picture.y == 0.79
    assert host.picture.scale == 0.3
    assert host.picture.corner_radius == 0.08
    assert host.picture.drop_shadow is not None
    assert host.picture.opacity == 0.8
    assert host.picture.keys == (Key(channel="opacity", frame=0, value=0.8),)
    border_asset = plan.project.asset("inset-main-border-card")
    assert border_asset.kind == "card"
    assert border_asset.card.fill == "#00000000"
    assert border_asset.card.border_width == 0.008
    assert _clip(plan.project, "InsetBorder", "inset-main-border-clip").span == FrameRange(
        start=0, end=48
    )
    _assert_roundtrip(plan)

    corners_path = "sequences/main/tracks/V1/clips/host/picture/corners"
    manual_corners = [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2], [0.1, 0.2]]
    manual = _manual(plan.project, corners_path, manual_corners)
    reapply = _edit(
        manual,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-main",
        action="reapply",
    )
    override = next(
        row for row in reapply.report["overrides"] if row["path"] == corners_path
    )
    assert override["restored"] is True
    assert _get(reapply.project, corners_path) == manual_corners
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-main",
        action="reset",
        reset=(corners_path,),
    )
    assert _get(reset.project, corners_path) == _get(plan.project, corners_path)
    assert corners_path in reset.report["reset"]

    updated = _edit(
        plan.project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-main",
        action="update",
        params={"border_width": 0.0},
    )
    assert updated.instance.metadata["border"] is False
    assert updated.instance.metadata["border_clip"] is None
    assert updated.instance.metadata["border_asset"] is None
    assert not any(track.id == "InsetBorder" for track in updated.project.sequence("main").tracks)
    assert not any(asset.id == "inset-main-border-card" for asset in updated.project.assets)

    deleted = _edit(
        plan.project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-main",
        action="delete",
    )
    original_host = _clip(deleted.project, "V1", "host")
    assert original_host.picture.x == 0.5
    assert original_host.picture.y == 0.5
    assert original_host.picture.scale == 1
    assert original_host.picture.crop == (0, 0, 1, 1)
    assert original_host.picture.corners is None
    assert original_host.picture.corner_radius == 0
    assert original_host.picture.drop_shadow is None
    assert original_host.picture.opacity == 0.8
    assert original_host.picture.keys == (Key(channel="opacity", frame=0, value=0.8),)
    assert deleted.project.components == ()
    assert not any(track.id == "InsetBorder" for track in deleted.project.sequence("main").tracks)
    assert not any(asset.id == "inset-main-border-card" for asset in deleted.project.assets)
    _assert_roundtrip(deleted)

    for bad in (
        {"box": [0.9, 0.1, 0.2, 0.2]},
        {"focus": [1.2, 0.5]},
        {"shadow_offset": [1.5, 0.0]},
        {"corner_radius": 0.6},
    ):
        with pytest.raises(ValueError):
            _edit(
                project,
                tmp_path,
                "multiview.presenter_inset",
                instance="bad",
                selection={"clips": ["host"]},
                params=bad,
            )

    overlay_project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "slides",
                        "asset": "deck",
                        "span": {"start": 0, "end": 48},
                    }
                ],
            }
        ],
        assets=[_solid("deck"), _solid("presenter")],
    )
    overlay = _edit(
        overlay_project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-overlay",
        inputs={"asset": "presenter", "source_in_frames": 6},
        params={"border_width": 0.0},
    )
    assert overlay.instance.metadata["mode"] == "overlay"
    assert overlay.instance.metadata["input_asset"] == "presenter"
    assert overlay.instance.metadata["track"] == "PresenterInset"
    assert overlay.instance.metadata["source_in"] == "1/4"
    assert overlay.instance.metadata["clip"] == "inset-overlay-inset"
    assert overlay.instance.metadata["span"] == [0, 48]
    overlay_clip = _clip(overlay.project, "PresenterInset", "inset-overlay-inset")
    assert overlay_clip.asset == "presenter"
    assert overlay_clip.source_in == Fraction(1, 4)
    assert overlay_clip.span == FrameRange(start=0, end=48)
    _assert_roundtrip(overlay)

    overlay_update = _edit(
        overlay.project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-overlay",
        action="update",
        params={"box": [0.66, 0.64, 0.28, 0.28]},
    )
    assert overlay_update.instance.metadata["clip"] == "inset-overlay-inset"
    assert overlay_update.instance.metadata["box"] == [0.66, 0.64, 0.28, 0.28]
    assert overlay_update.instance.metadata["source_in"] == "1/4"
    assert overlay_update.instance.metadata["track_created"] is True
    assert _clip(overlay_update.project, "PresenterInset", "inset-overlay-inset").source_in == Fraction(1, 4)

    overlay_deleted = _edit(
        overlay.project,
        tmp_path,
        "multiview.presenter_inset",
        instance="inset-overlay",
        action="delete",
    )
    assert overlay_deleted.project.components == ()
    assert [track.id for track in overlay_deleted.project.sequence("main").tracks] == ["V1"]
    assert _clip(overlay_deleted.project, "V1", "slides").asset == "deck"


def test_side_by_side_geometry_resolution_overrides_and_picture_preservation(tmp_path):
    tracks = [
        {
            "id": "V1",
            "kind": "video",
            "clips": [
                {
                    "id": "left-clip",
                    "asset": "left_asset",
                    "span": {"start": 0, "end": 48},
                    "picture": {
                        "opacity": 0.9,
                        "mask": {
                            "shape": "ellipse",
                            "x": 0.5,
                            "y": 0.5,
                            "width": 0.25,
                            "height": 0.25,
                        },
                        "keys": [{"channel": "opacity", "frame": 0, "value": 0.9}],
                    },
                }
            ],
        },
        {
            "id": "V2",
            "kind": "video",
            "clips": [
                {
                    "id": "right-clip",
                    "asset": "right_asset",
                    "span": {"start": 0, "end": 48},
                    "picture": {
                        "opacity": 0.85,
                        "keys": [{"channel": "opacity", "frame": 0, "value": 0.85}],
                    },
                }
            ],
        },
    ]
    project = _project(tracks)
    plan = _edit(
        project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-main",
        preset="default",
        selection={"roles": {"left": "left-clip", "right": "right-clip"}},
    )
    metadata = plan.instance.metadata
    assert metadata["clip_a"] == "left-clip" and metadata["track_a"] == "V1"
    assert metadata["clip_b"] == "right-clip" and metadata["track_b"] == "V2"
    assert metadata["box_a"] == [0.0, 0.0, 0.49, 1.0]
    assert metadata["box_b"] == [0.51, 0.0, 0.49, 1.0]
    assert metadata["crop_a"] == [0.255, 0.0, 0.745, 1.0]
    assert metadata["crop_b"] == [0.255, 0.0, 0.745, 1.0]
    assert metadata["corners_a"] == [
        [0.0, 0.0],
        [0.49, 0.0],
        [0.49, 1.0],
        [0.0, 1.0],
    ]
    assert metadata["corners_b"] == [
        [0.51, 0.0],
        [1.0, 0.0],
        [1.0, 1.0],
        [0.51, 1.0],
    ]
    left = _clip(plan.project, "V1", "left-clip")
    right = _clip(plan.project, "V2", "right-clip")
    assert left.picture.crop == (0.255, 0.0, 0.745, 1.0)
    assert left.picture.corners == (
        (0.0, 0.0),
        (0.49, 0.0),
        (0.49, 1.0),
        (0.0, 1.0),
    )
    assert right.picture.crop == (0.255, 0.0, 0.745, 1.0)
    assert left.picture.mask == Mask(
        shape="ellipse", x=0.5, y=0.5, width=0.25, height=0.25
    )
    assert left.picture.keys == (Key(channel="opacity", frame=0, value=0.9),)
    assert right.picture.keys == (Key(channel="opacity", frame=0, value=0.85),)
    assert left.picture.corner_radius == 0.04
    assert left.picture.drop_shadow is None
    assert len(plan.proposal.operations) == 2
    _assert_roundtrip(plan)

    vertical = _edit(
        plan.project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-main",
        action="update",
        params={"layout": "top-bottom", "gap": 0.04, "margin": 0.02, "shadow": True},
    )
    vmeta = vertical.instance.metadata
    assert vmeta["box_a"] == [0.02, 0.02, 0.96, 0.46]
    assert vmeta["box_b"] == [0.02, 0.52, 0.96, 0.46]
    assert vmeta["shadow"] is True
    for box, crop in (
        (vmeta["box_a"], vmeta["crop_a"]),
        (vmeta["box_b"], vmeta["crop_b"]),
    ):
        assert 0 <= crop[0] < crop[2] <= 1
        assert 0 <= crop[1] < crop[3] <= 1
        assert box[0] + box[2] <= 1.0 and box[1] + box[3] <= 1.0
    assert _clip(vertical.project, "V1", "left-clip").picture.drop_shadow is not None
    _assert_roundtrip(vertical)

    inputs_plan = _edit(
        project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-inputs",
        inputs={"b": "right-clip", "a": "left-clip"},
    )
    assert inputs_plan.instance.metadata["clip_a"] == "left-clip"
    assert inputs_plan.instance.metadata["clip_b"] == "right-clip"
    selected_plan = _edit(
        project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-selected",
        selection={"clips": ["left-clip", "right-clip"]},
    )
    assert selected_plan.instance.metadata["clip_ids"] == ["left-clip", "right-clip"]

    spaced = _edit(
        project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-spaced",
        preset="spaced",
        selection={"clips": ["left-clip", "right-clip"]},
    )
    assert _clip(spaced.project, "V1", "left-clip").picture.drop_shadow is not None
    assert _clip(spaced.project, "V2", "right-clip").picture.drop_shadow is not None
    spaced_deleted = _edit(
        spaced.project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-spaced",
        action="delete",
    )
    restored_left = _clip(spaced_deleted.project, "V1", "left-clip")
    restored_right = _clip(spaced_deleted.project, "V2", "right-clip")
    assert restored_left.picture.crop == (0, 0, 1, 1)
    assert restored_left.picture.corners is None
    assert restored_left.picture.corner_radius == 0
    assert restored_left.picture.drop_shadow is None
    assert restored_left.picture.mask is not None
    assert restored_left.picture.keys == (Key(channel="opacity", frame=0, value=0.9),)
    assert restored_right.picture.crop == (0, 0, 1, 1)
    assert restored_right.picture.drop_shadow is None
    assert restored_right.picture.keys == (Key(channel="opacity", frame=0, value=0.85),)
    assert spaced_deleted.project.components == ()

    crop_path = "sequences/main/tracks/V1/clips/left-clip/picture/crop"
    manual = _manual(plan.project, crop_path, [0.1, 0.1, 0.9, 0.9])
    reapply = _edit(
        manual,
        tmp_path,
        "multiview.side_by_side",
        instance="split-main",
        action="reapply",
    )
    row = next(row for row in reapply.report["overrides"] if row["path"] == crop_path)
    assert row["restored"] is True
    assert _get(reapply.project, crop_path) == [0.1, 0.1, 0.9, 0.9]
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-main",
        action="reset",
        reset=(crop_path,),
    )
    assert _get(reset.project, crop_path) == _get(plan.project, crop_path)
    deleted = _edit(
        plan.project,
        tmp_path,
        "multiview.side_by_side",
        instance="split-main",
        action="delete",
    )
    assert _clip(deleted.project, "V1", "left-clip").picture.crop == (0, 0, 1, 1)
    assert _clip(deleted.project, "V1", "left-clip").picture.mask is not None
    assert deleted.project.components == ()

    with pytest.raises(ValueError, match="leave positive space"):
        _edit(
            project,
            tmp_path,
            "multiview.side_by_side",
            instance="bad-gap",
            selection={"clips": ["left-clip", "right-clip"]},
            params={"gap": 0.4, "margin": 0.35},
        )
    with pytest.raises(ValueError, match="focus_a"):
        _edit(
            project,
            tmp_path,
            "multiview.side_by_side",
            instance="bad-focus",
            selection={"clips": ["left-clip", "right-clip"]},
            params={"focus_a": [1.5, 0.5]},
        )
    with pytest.raises(ValueError, match="missing"):
        _edit(
            project,
            tmp_path,
            "multiview.side_by_side",
            instance="missing",
            inputs={"a": "left-clip"},
        )
    with pytest.raises(ValueError, match="distinct"):
        _edit(
            project,
            tmp_path,
            "multiview.side_by_side",
            instance="same",
            inputs={"a": "left-clip", "b": "left-clip"},
        )
    with pytest.raises(ValueError, match="exactly two selected"):
        _edit(
            project,
            tmp_path,
            "multiview.side_by_side",
            instance="only-one",
            selection={"clips": ["left-clip"]},
        )


def test_four_up_resolution_distinct_errors_geometry_and_ownership(tmp_path):
    tracks = []
    for index in range(1, 5):
        picture = (
            {
                "opacity": 0.9,
                "mask": {
                    "shape": "ellipse",
                    "x": 0.5,
                    "y": 0.5,
                    "width": 0.2,
                    "height": 0.2,
                },
                "keys": [{"channel": "opacity", "frame": 0, "value": 0.9}],
            }
            if index == 1
            else {}
        )
        tracks.append(
            {
                "id": f"V{index}",
                "kind": "video",
                "clips": [
                    {
                        "id": f"c{index}",
                        "asset": f"a{index}",
                        "span": {"start": 0, "end": 48},
                        "picture": picture,
                    }
                ],
            }
        )
    project = _project(tracks)
    plan = _edit(
        project,
        tmp_path,
        "multiview.four_up",
        instance="grid-main",
        preset="framed",
        selection={"clips": ["c1", "c2", "c3", "c4"]},
    )
    metadata = plan.instance.metadata
    assert metadata["panel_count"] == 4
    assert metadata["gap"] == 0.03 and metadata["margin"] == 0.03
    assert metadata["clip_ids"] == ["c1", "c2", "c3", "c4"]
    panels = {panel["panel"]: panel for panel in metadata["panels"]}
    assert panels["top_left"]["box"] == [0.03, 0.03, 0.455, 0.455]
    assert panels["top_right"]["box"] == [0.515, 0.03, 0.455, 0.455]
    assert panels["bottom_left"]["box"] == [0.03, 0.515, 0.455, 0.455]
    assert panels["bottom_right"]["box"] == [0.515, 0.515, 0.455, 0.455]
    for panel in panels.values():
        assert panel["crop"] == [0, 0, 1, 1]
        box = panel["box"]
        assert panel["corners"] == [
            [box[0], box[1]],
            [box[0] + box[2], box[1]],
            [box[0] + box[2], box[1] + box[3]],
            [box[0], box[1] + box[3]],
        ]
    for slot, box in (
        ("top_left", [0.03, 0.03, 0.455, 0.455]),
        ("top_right", [0.515, 0.03, 0.455, 0.455]),
        ("bottom_left", [0.03, 0.515, 0.455, 0.455]),
        ("bottom_right", [0.515, 0.515, 0.455, 0.455]),
    ):
        clip = _clip(plan.project, metadata["panel_tracks"][slot], metadata["panel_clips"][slot])
        assert clip.picture.corners[0] == (box[0], box[1])
        assert clip.picture.crop == (0, 0, 1, 1)
        assert clip.picture.corner_radius == 0.04
        assert clip.picture.drop_shadow is not None
    first = _clip(plan.project, "V1", "c1")
    assert first.picture.mask is not None
    assert first.picture.keys == (Key(channel="opacity", frame=0, value=0.9),)
    assert len(plan.proposal.operations) == 4
    _assert_roundtrip(plan)

    inputs_plan = _edit(
        project,
        tmp_path,
        "multiview.four_up",
        instance="grid-inputs",
        inputs={"clips": ["c1", "c2", "c3", "c4"]},
        preset="default",
    )
    assert inputs_plan.instance.metadata["panel_clips"]["bottom_right"] == "c4"
    roles_plan = _edit(
        project,
        tmp_path,
        "multiview.four_up",
        instance="grid-roles",
        selection={
            "roles": {"tl": "c1", "tr": "c2", "bl": "c3", "br": "c4"}
        },
        preset="default",
    )
    assert roles_plan.instance.metadata["clip_ids"] == ["c1", "c2", "c3", "c4"]

    with pytest.raises(ValueError, match="distinct"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="dup",
            inputs={"clips": ["c1", "c1", "c3", "c4"]},
        )
    with pytest.raises(ValueError, match="distinct"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="dup-roles",
            selection={
                "roles": {"a": "c1", "b": "c1", "c": "c3", "d": "c4"}
            },
        )
    with pytest.raises(ValueError, match="exactly four distinct selected"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="three",
            selection={"clips": ["c1", "c2", "c3"]},
        )
    with pytest.raises(ValueError, match="missing"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="partial",
            selection={"roles": {"top_left": "c1"}},
        )
    with pytest.raises(ValueError, match="leave positive space"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="bad-geometry",
            selection={"clips": ["c1", "c2", "c3", "c4"]},
            params={"gap": 0.4, "margin": 0.35},
        )
    with pytest.raises(ValueError, match="focus"):
        _edit(
            project,
            tmp_path,
            "multiview.four_up",
            instance="bad-focus",
            selection={"clips": ["c1", "c2", "c3", "c4"]},
            params={"focus": [-0.1, 0.5]},
        )

    crop_path = "sequences/main/tracks/V2/clips/c2/picture/crop"
    manual = _manual(plan.project, crop_path, [0.1, 0.1, 0.9, 0.9])
    reapply = _edit(
        manual,
        tmp_path,
        "multiview.four_up",
        instance="grid-main",
        action="reapply",
    )
    row = next(row for row in reapply.report["overrides"] if row["path"] == crop_path)
    assert row["restored"] is True
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.four_up",
        instance="grid-main",
        action="reset",
        reset=(crop_path,),
    )
    assert _get(reset.project, crop_path) == _get(plan.project, crop_path)
    deleted = _edit(
        plan.project,
        tmp_path,
        "multiview.four_up",
        instance="grid-main",
        action="delete",
    )
    for index in range(1, 5):
        clip = _clip(deleted.project, f"V{index}", f"c{index}")
        assert clip.picture.corners is None
        assert clip.picture.crop == (0, 0, 1, 1)
        assert clip.picture.corner_radius == 0
        assert clip.picture.drop_shadow is None
    assert _clip(deleted.project, "V1", "c1").picture.mask is not None
    assert _clip(deleted.project, "V1", "c1").picture.keys == (
        Key(channel="opacity", frame=0, value=0.9),
    )
    assert deleted.project.components == ()


def test_detail_magnifier_overlay_mapping_update_delete_and_errors(tmp_path):
    main = Clip(
        id="main-shot",
        asset="scene",
        span=FrameRange(start=0, end=48),
        source_in=Fraction(1, 2),
        rate=Fraction(2),
        end_rate=Fraction(1),
        interpolation="blend",
        picture=Picture(opacity=0.7),
    )
    project = Project(
        assets=[Asset(id="scene", kind="solid", solid="#338866")],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                width=64,
                height=48,
                tracks=[Track(id="V1", kind="video", clips=[main])],
            )
        ],
    )
    plan = _edit(
        project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="detail-main",
        preset="default",
        selection={"clips": ["main-shot"]},
    )
    metadata = plan.instance.metadata
    assert metadata["mode"] == "overlay"
    assert metadata["main_clip"] == "main-shot"
    assert metadata["source_clip"] == "main-shot"
    assert metadata["clip"] == "detail-main-detail"
    assert metadata["track"] == "DetailMagnifier"
    assert metadata["track_created"] is True
    assert metadata["region"] == [0.25, 0.25, 0.5, 0.5]
    assert metadata["crop"] == [0.25, 0.25, 0.75, 0.75]
    assert metadata["mapping"] == {
        "source_in": "1/2",
        "rate": "2",
        "end_rate": "1",
        "interpolation": "blend",
        "nested": False,
    }
    overlay = _clip(plan.project, "DetailMagnifier", "detail-main-detail")
    assert overlay.asset == "scene"
    assert overlay.span == main.span
    assert overlay.source_in == Fraction(1, 2)
    assert overlay.rate == Fraction(2)
    assert overlay.end_rate == Fraction(1)
    assert overlay.interpolation == "blend"
    assert overlay.picture.crop == (0.25, 0.25, 0.75, 0.75)
    assert overlay.picture.corners is not None
    assert overlay.picture.corner_radius == 0.06
    assert overlay.picture.drop_shadow is not None
    assert _clip(plan.project, "V1", "main-shot").picture == Picture(opacity=0.7)
    _assert_roundtrip(plan)

    updated = _edit(
        plan.project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="detail-main",
        action="update",
        params={"region": [0.3, 0.3, 0.4, 0.4], "box": [0.66, 0.58, 0.24, 0.24]},
    )
    assert updated.instance.metadata["clip"] == "detail-main-detail"
    assert updated.instance.metadata["crop"] == [0.3, 0.3, 0.7, 0.7]
    assert updated.instance.metadata["box"] == [0.66, 0.58, 0.24, 0.24]
    updated_overlay = _clip(updated.project, "DetailMagnifier", "detail-main-detail")
    assert updated_overlay.picture.crop == (0.3, 0.3, 0.7, 0.7)
    assert updated_overlay.rate == Fraction(2)
    _assert_roundtrip(updated)

    picture_path = (
        "sequences/main/tracks/DetailMagnifier/clips/detail-main-detail/picture"
    )
    changed = _manual(
        plan.project,
        picture_path,
        {
            "crop": [0.1, 0.1, 0.9, 0.9],
            "corners": [[0.1, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]],
            "x": 0.5,
            "y": 0.5,
            "scale": 1.0,
            "rotation": 0.0,
            "opacity": 1.0,
            "fit": "contain",
            "blend": "normal",
            "corner_radius": 0.0,
        },
    )
    reapply = _edit(
        changed,
        tmp_path,
        "multiview.detail_magnifier",
        instance="detail-main",
        action="reapply",
    )
    row = next(row for row in reapply.report["overrides"] if row["path"] == picture_path)
    assert row["restored"] is True
    assert _get(reapply.project, picture_path)["crop"] == [0.1, 0.1, 0.9, 0.9]
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="detail-main",
        action="reset",
        reset=(picture_path,),
    )
    assert _get(reset.project, picture_path)["crop"] == [0.25, 0.25, 0.75, 0.75]
    deleted = _edit(
        plan.project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="detail-main",
        action="delete",
    )
    assert deleted.project.components == ()
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert _clip(deleted.project, "V1", "main-shot").picture == Picture(opacity=0.7)

    two_clip_project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "m",
                        "asset": "ma",
                        "span": {"start": 0, "end": 48},
                        "picture": {"opacity": 0.9},
                    }
                ],
            },
            {
                "id": "V2",
                "kind": "video",
                "clips": [
                    {
                        "id": "d",
                        "asset": "da",
                        "span": {"start": 0, "end": 48},
                        "picture": {"opacity": 0.8},
                    }
                ],
            },
        ]
    )
    transform = _edit(
        two_clip_project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="mag-transform",
        preset="default",
        selection={"roles": {"main": "m", "detail": "d"}},
    )
    tmeta = transform.instance.metadata
    assert tmeta["mode"] == "transform"
    assert tmeta["clip"] == "d" and tmeta["track"] == "V2"
    assert tmeta["detail_clip"] == "d" and tmeta["main_clip"] == "m"
    assert tmeta["track_created"] is False
    detail = _clip(transform.project, "V2", "d")
    assert detail.picture.crop == (0.25, 0.25, 0.75, 0.75)
    assert detail.picture.opacity == 0.8
    assert detail.picture.corners is not None
    assert _clip(transform.project, "V1", "m").picture == Picture(opacity=0.9)
    selected_transform = _edit(
        two_clip_project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="mag-selected",
        preset="default",
        selection={"clips": ["m", "d"]},
        inputs={"detail": "d"},
    )
    assert selected_transform.instance.metadata["detail_clip"] == "d"
    assert selected_transform.instance.metadata["main_clip"] == "m"
    transform_deleted = _edit(
        transform.project,
        tmp_path,
        "multiview.detail_magnifier",
        instance="mag-transform",
        action="delete",
    )
    restored_detail = _clip(transform_deleted.project, "V2", "d")
    assert restored_detail.picture.crop == (0, 0, 1, 1)
    assert restored_detail.picture.corners is None
    assert restored_detail.picture.corner_radius == 0
    assert restored_detail.picture.drop_shadow is None
    assert restored_detail.picture.opacity == 0.8
    assert _clip(transform_deleted.project, "V1", "m").picture == Picture(opacity=0.9)

    with pytest.raises(ValueError, match="region"):
        _edit(
            project,
            tmp_path,
            "multiview.detail_magnifier",
            instance="bad-region",
            selection={"clips": ["main-shot"]},
            params={"region": [0.8, 0.2, 0.4, 0.4]},
        )
    with pytest.raises(ValueError, match="region aspect"):
        _edit(
            project,
            tmp_path,
            "multiview.detail_magnifier",
            instance="bad-aspect",
            selection={"clips": ["main-shot"]},
            params={"region": [0.2, 0.2, 0.5, 0.25]},
        )
    with pytest.raises(ValueError, match="overlap its source clip"):
        _edit(
            project,
            tmp_path,
            "multiview.detail_magnifier",
            instance="overlap",
            selection={"roles": {"overlay": "main-shot"}},
        )
    with pytest.raises(ValueError, match="distinct clips"):
        _edit(
            two_clip_project,
            tmp_path,
            "multiview.detail_magnifier",
            instance="same-clip",
            selection={"roles": {"main": "d", "detail": "d"}},
        )


def test_comparison_wipe_split_animation_conflicts_and_restore(tmp_path):
    project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "clip-a",
                        "asset": "before",
                        "span": {"start": 0, "end": 36},
                        "picture": {"opacity": 0.9},
                    }
                ],
            },
            {
                "id": "V2",
                "kind": "video",
                "clips": [
                    {
                        "id": "clip-b",
                        "asset": "after",
                        "span": {"start": 12, "end": 48},
                        "picture": {
                            "opacity": 0.95,
                            "keys": [
                                {"channel": "opacity", "frame": 0, "value": 0.95}
                            ],
                        },
                    }
                ],
            },
        ]
    )
    plan = _edit(
        project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-main",
        preset="default",
        selection={"roles": {"a": "clip-a", "b": "clip-b"}},
    )
    metadata = plan.instance.metadata
    assert metadata["top_clip"] == "clip-b" and metadata["top_slot"] == "b"
    assert metadata["bottom_clip"] == "clip-a" and metadata["top_side"] == "right"
    assert metadata["overlap"] == [12, 36]
    assert metadata["initial_mask_x"] == 0.75
    assert metadata["initial_mask_width"] == 0.5
    assert metadata["mask"] == {
        "shape": "rectangle",
        "x": 0.75,
        "y": 0.5,
        "width": 0.5,
        "height": 1.0,
        "feather": 0.0,
        "invert": False,
        "action": "clip",
    }
    top = _clip(plan.project, "V2", "clip-b")
    assert top.picture.mask == Mask(
        shape="rectangle",
        x=0.75,
        y=0.5,
        width=0.5,
        height=1.0,
        feather=0.0,
        invert=False,
        action="clip",
    )
    assert top.picture.keys == (Key(channel="opacity", frame=0, value=0.95),)
    assert top.picture.opacity == 0.95
    assert _clip(plan.project, "V1", "clip-a").picture == Picture(opacity=0.9)
    assert plan.proposal.operations[0].op == "picture"
    _assert_roundtrip(plan)

    left_top_project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "bottom-b",
                        "asset": "bb",
                        "span": {"start": 0, "end": 48},
                    }
                ],
            },
            {
                "id": "V2",
                "kind": "video",
                "clips": [
                    {
                        "id": "top-a",
                        "asset": "aa",
                        "span": {"start": 0, "end": 48},
                    }
                ],
            },
        ]
    )
    left_plan = _edit(
        left_top_project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-left",
        selection={"roles": {"a": "top-a", "b": "bottom-b"}},
        params={"split": 0.25},
    )
    lmeta = left_plan.instance.metadata
    assert lmeta["top_slot"] == "a" and lmeta["top_side"] == "left"
    assert lmeta["initial_mask_x"] == 0.125
    assert lmeta["initial_mask_width"] == 0.25
    left_top = _clip(left_plan.project, "V2", "top-a")
    assert left_top.picture.mask == Mask(
        shape="rectangle",
        x=0.125,
        y=0.5,
        width=0.25,
        height=1.0,
        action="clip",
    )

    animated = _edit(
        project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-animated",
        preset="sweep",
        selection={"roles": {"a": "clip-a", "b": "clip-b"}},
    )
    ameta = animated.instance.metadata
    assert ameta["animated"] is True
    assert ameta["mask_key_count"] == 4
    assert ameta["split"] == 0.15 and ameta["end_split"] == 0.85
    assert ameta["initial_mask_x"] == 0.575
    assert ameta["initial_mask_width"] == 0.85
    animated_top = _clip(animated.project, "V2", "clip-b")
    by_channel = {}
    for key in animated_top.picture.keys:
        by_channel.setdefault(key.channel, []).append(key)
    assert by_channel["opacity"] == [Key(channel="opacity", frame=0, value=0.95)]
    last = 35
    assert by_channel["mask_x"][0].frame == 0
    assert by_channel["mask_x"][0].value == 0.575
    assert by_channel["mask_x"][0].ease == "in-out"
    assert by_channel["mask_x"][1].frame == last
    assert by_channel["mask_x"][1].value == 0.925
    assert by_channel["mask_w"][0].frame == 0
    assert by_channel["mask_w"][0].value == 0.85
    assert by_channel["mask_w"][1].frame == last
    assert by_channel["mask_w"][1].value == 0.15
    mid_x = animated_top.picture.at("mask_x", 17, 0.575)
    assert 0.575 < mid_x < 0.925
    _assert_roundtrip(animated)

    static_update = _edit(
        animated.project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-animated",
        action="update",
        params={"end_split": None},
    )
    assert static_update.instance.metadata["animated"] is False
    assert static_update.instance.metadata["mask_key_count"] == 0
    static_top = _clip(static_update.project, "V2", "clip-b")
    assert static_top.picture.keys == (Key(channel="opacity", frame=0, value=0.95),)
    _assert_roundtrip(static_update)

    mask_path = "sequences/main/tracks/V2/clips/clip-b/picture/mask"
    manual_plan = _manual(
        animated.project,
        mask_path,
        {
            "shape": "rectangle",
            "x": 0.4,
            "y": 0.5,
            "width": 0.2,
            "height": 1.0,
            "feather": 0.0,
            "invert": False,
            "action": "clip",
        },
    )
    reapply = _edit(
        manual_plan,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-animated",
        action="reapply",
    )
    row = next(row for row in reapply.report["overrides"] if row["path"] == mask_path)
    assert row["restored"] is True
    assert _get(reapply.project, mask_path)["x"] == 0.4
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-animated",
        action="reset",
        reset=(mask_path,),
    )
    assert _get(reset.project, mask_path)["x"] == 0.575
    deleted = _edit(
        animated.project,
        tmp_path,
        "multiview.comparison_wipe",
        instance="wipe-animated",
        action="delete",
    )
    restored_top = _clip(deleted.project, "V2", "clip-b")
    assert restored_top.picture.mask is None
    assert restored_top.picture.keys == (Key(channel="opacity", frame=0, value=0.95),)
    assert restored_top.picture.opacity == 0.95
    assert deleted.project.components == ()

    masked_project = _manual(
        project,
        mask_path,
        {
            "shape": "ellipse",
            "x": 0.5,
            "y": 0.5,
            "width": 0.2,
            "height": 0.2,
        },
    )
    with pytest.raises(ValueError, match="already has a picture mask"):
        _edit(
            masked_project,
            tmp_path,
            "multiview.comparison_wipe",
            instance="mask-conflict",
            selection={"clips": ["clip-a", "clip-b"]},
        )
    keys_path = "sequences/main/tracks/V2/clips/clip-b/picture/keys"
    manual_keys = _manual(
        plan.project,
        keys_path,
        [
            {"channel": "opacity", "frame": 0, "value": 0.95},
            {"channel": "mask_x", "frame": 0, "value": 0.5},
        ],
    )
    with pytest.raises(ValueError, match="mask_x/mask_y/mask_w/mask_h"):
        _edit(
            manual_keys,
            tmp_path,
            "multiview.comparison_wipe",
            instance="wipe-main",
            action="update",
            params={"end_split": 0.8},
        )
    with pytest.raises(ValueError, match="different tracks"):
        _edit(
            _project(
                [
                    {
                        "id": "V1",
                        "kind": "video",
                        "clips": [
                            {
                                "id": "one",
                                "asset": "a",
                                "span": {"start": 0, "end": 24},
                            },
                            {
                                "id": "two",
                                "asset": "b",
                                "span": {"start": 24, "end": 48},
                            },
                        ],
                    }
                ]
            ),
            tmp_path,
            "multiview.comparison_wipe",
            instance="same-track",
            selection={"clips": ["one", "two"]},
        )
    with pytest.raises(ValueError, match="overlapping"):
        _edit(
            _project(
                [
                    {
                        "id": "V1",
                        "kind": "video",
                        "clips": [
                            {
                                "id": "early",
                                "asset": "a",
                                "span": {"start": 0, "end": 12},
                            }
                        ],
                    },
                    {
                        "id": "V2",
                        "kind": "video",
                        "clips": [
                            {
                                "id": "late",
                                "asset": "b",
                                "span": {"start": 24, "end": 48},
                            }
                        ],
                    },
                ]
            ),
            tmp_path,
            "multiview.comparison_wipe",
            instance="gap",
            selection={"clips": ["early", "late"]},
        )
    with pytest.raises(ValueError, match="at least two frames"):
        _edit(
            _project(
                [
                    {
                        "id": "V1",
                        "kind": "video",
                        "clips": [
                            {
                                "id": "short-a",
                                "asset": "a",
                                "span": {"start": 0, "end": 1},
                            }
                        ],
                    },
                    {
                        "id": "V2",
                        "kind": "video",
                        "clips": [
                            {
                                "id": "short-b",
                                "asset": "b",
                                "span": {"start": 0, "end": 1},
                            }
                        ],
                    },
                ]
            ),
            tmp_path,
            "multiview.comparison_wipe",
            instance="short",
            selection={"clips": ["short-a", "short-b"]},
            params={"end_split": 0.8},
        )
    with pytest.raises(ValueError, match="distinct"):
        _edit(
            project,
            tmp_path,
            "multiview.comparison_wipe",
            instance="same-clip",
            selection={"roles": {"a": "clip-a", "b": "clip-a"}},
        )
    with pytest.raises(ValueError, match="both clips"):
        _edit(
            project,
            tmp_path,
            "multiview.comparison_wipe",
            instance="one-slot",
            inputs={"a": "clip-a"},
        )


def test_data_overlay_formats_fallback_validation_and_cleanup(tmp_path):
    base_project = _project(
        [
            {
                "id": "V1",
                "kind": "video",
                "clips": [
                    {
                        "id": "base",
                        "asset": "base_solid",
                        "span": {"start": 0, "end": 48},
                    }
                ],
            }
        ]
    )
    plan = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-main",
        preset="default",
        inputs={
            "series": [
                {"frame": 0, "value": 1},
                {"frame": 12, "value": 2},
                {"frame": 24, "value": 3},
            ]
        },
    )
    metadata = plan.instance.metadata
    assert metadata["event_count"] == 3
    assert metadata["asset_count"] == 3
    assert metadata["clip_ids"] == [
        "readout-main-clip-1",
        "readout-main-clip-2",
        "readout-main-clip-3",
    ]
    assert metadata["assets"] == [
        "readout-main-card-1",
        "readout-main-card-2",
        "readout-main-card-3",
    ]
    assert metadata["track"] == "DataOverlay"
    assert metadata["track_created"] is True
    assert [row["display"] for row in metadata["readouts"]] == ["1", "2", "3"]
    assert [(row["frame"], row["end"]) for row in metadata["readouts"]] == [
        (0, 12),
        (12, 24),
        (24, 48),
    ]
    for index in range(1, 4):
        asset = plan.project.asset(f"readout-main-card-{index}")
        assert asset.kind == "card"
        assert asset.card.lines[0].text == str(index)
        clip = _clip(plan.project, "DataOverlay", f"readout-main-clip-{index}")
        assert clip.asset == f"readout-main-card-{index}"
        assert clip.span == FrameRange(
            start=(index - 1) * 12, end=index * 12 if index < 3 else 48
        )
    _assert_roundtrip(plan)

    deduped = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-dedupe",
        inputs={
            "series": [
                {"frame": 0, "value": 4},
                {"frame": 12, "value": 5},
                {"frame": 24, "value": 4},
            ]
        },
    )
    assert deduped.instance.metadata["asset_count"] == 2
    assert deduped.instance.metadata["readout_count"] == 3
    assert deduped.instance.metadata["readouts"][0]["asset"] == "readout-dedupe-card-1"
    assert deduped.instance.metadata["readouts"][2]["asset"] == "readout-dedupe-card-1"

    held = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-held",
        inputs={"series": {"6": 7}},
        params={"hold_frames": 10},
    )
    assert held.instance.metadata["readouts"][0]["frame"] == 6
    assert held.instance.metadata["readouts"][0]["end"] == 16
    assert _clip(held.project, "DataOverlay", "readout-held-clip-1").span == FrameRange(
        start=6, end=16
    )

    formatted = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-format",
        inputs={
            "series": {
                "24": {"text": "Done", "unit": "%"},
                "0": {"value": 2.5, "decimals": 2, "prefix": "P=", "suffix": "!"},
            }
        },
    )
    displays = [row["display"] for row in formatted.instance.metadata["readouts"]]
    assert displays == ["P=2.50!", "Done%"]
    assert [row["frame"] for row in formatted.instance.metadata["readouts"]] == [0, 24]

    pairs = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-pairs",
        inputs={"series": [[0, 1], [12, "done"]]},
    )
    assert [row["display"] for row in pairs.instance.metadata["readouts"]] == ["1", "done"]
    assert pairs.instance.metadata["readouts"][1]["end"] == 48

    minimal = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-minimal",
        inputs={"series": [{"at": 4, "value": 8}]},
    )
    assert minimal.instance.metadata["readouts"][0]["display"] == "8"

    fewer = _edit(
        plan.project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-main",
        action="update",
        inputs={"series": [{"frame": 0, "value": 9}]},
    )
    assert fewer.instance.metadata["asset_count"] == 1
    assert fewer.instance.metadata["clip_ids"] == ["readout-main-clip-1"]
    assert fewer.instance.metadata["assets"] == ["readout-main-card-1"]
    assert not any(
        asset.id == "readout-main-card-2" for asset in fewer.project.assets
    )
    assert [clip.id for clip in _track(fewer.project, "DataOverlay").clips] == [
        "readout-main-clip-1"
    ]

    picture_path = "sequences/main/tracks/DataOverlay/clips/readout-main-clip-1/picture"
    manual = _manual(plan.project, picture_path, {"opacity": 0.4})
    reapply = _edit(
        manual,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-main",
        action="reapply",
    )
    row = next(row for row in reapply.report["overrides"] if row["path"] == picture_path)
    assert row["restored"] is True
    assert _get(reapply.project, picture_path)["opacity"] == 0.4
    reset = _edit(
        reapply.project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-main",
        action="reset",
        reset=(picture_path,),
    )
    assert _get(reset.project, picture_path)["opacity"] == 1.0
    assert reset.instance.metadata["event_count"] == 3

    deleted = _edit(
        plan.project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-main",
        action="delete",
    )
    assert deleted.project.components == ()
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert [asset.id for asset in deleted.project.assets] == ["base_solid"]
    assert _clip(deleted.project, "V1", "base").asset == "base_solid"

    missing = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-missing",
        inputs={},
    )
    assert missing.proposal.operations == ()
    assert missing.instance.metadata["fallback"] is True
    assert missing.instance.metadata["missing_series"] is True
    assert missing.instance.metadata["event_count"] == 0
    assert missing.instance.metadata["track"] is None
    hint = next(hint for hint in missing.proposal.hints if hint.kind == "fallback")
    assert hint.fallback is True
    assert "inputs.series" in hint.reason
    empty = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-empty",
        inputs={"series": []},
    )
    assert empty.proposal.operations == ()
    assert empty.instance.metadata["fallback"] is True
    assert empty.instance.metadata["missing_series"] is False
    assert empty.instance.metadata["empty_series"] is True
    empty_map = _edit(
        base_project,
        tmp_path,
        "multiview.data_overlay",
        instance="readout-empty-map",
        inputs={"series": {}},
    )
    assert empty_map.instance.metadata["fallback"] is True

    invalid_series = [
        ({"series": [{"frame": 12, "value": 1}, {"frame": 0, "value": 2}]}, "strictly increasing"),
        ({"series": [{"frame": 0, "value": 1}, {"frame": 0, "value": 2}]}, "strictly increasing"),
        ({"series": [{"frame": -1, "value": 1}]}, "must not be negative"),
        ({"series": [{"frame": "0", "value": 1}]}, "integer timeline frame"),
        ({"series": {"0": 1, "00": 2}}, "duplicate frame"),
        ({"series": {"-1": 1}}, "non-negative integer string"),
        ({"series": {"x": 1}}, "non-negative integer string"),
        ({"series": [{"frame": 0, "value": 1, "nope": 2}]}, "Unknown inputs.series\\[0\\] field: nope"),
        ({"series": [{"frame": 0, "value": 1, "text": "x"}]}, "cannot set both value and text"),
        ({"series": [{"frame": 0}]}, "requires value or text"),
        ({"series": [{"frame": 0, "at": 1, "value": 2}]}, "cannot set both frame and at"),
        ({"series": {"0": {"frame": 0, "value": 1}}}, "must not repeat frame or at"),
        ({"series": [{"frame": 0, "value": True}]}, "finite number or text"),
        ({"series": [{"frame": 0, "value": [1]}]}, "finite number or text"),
        ({"series": [{"frame": 0, "value": 1, "decimals": 7}]}, "integer from 0 to 6"),
        ({"series": "nope"}, "list of entries or a frame-keyed object"),
        ({"series": [1, 2]}, "object or \\[frame, value_or_text\\] pair"),
    ]
    for inputs, message in invalid_series:
        with pytest.raises(ValueError, match=message):
            _edit(
                base_project,
                tmp_path,
                "multiview.data_overlay",
                instance="readout-invalid",
                inputs=inputs,
            )
    with pytest.raises(ValueError, match="unknown field"):
        _edit(
            base_project,
            tmp_path,
            "multiview.data_overlay",
            instance="readout-template",
            inputs={"series": {"0": 1}},
            params={"template": "{nope}"},
        )
    with pytest.raises(ValueError, match="could not be formatted"):
        _edit(
            base_project,
            tmp_path,
            "multiview.data_overlay",
            instance="readout-spec",
            inputs={"series": {"0": 1}},
            params={"template": "{value:zzz}"},
        )
    with pytest.raises(ValueError, match="rendered empty text"):
        _edit(
            base_project,
            tmp_path,
            "multiview.data_overlay",
            instance="readout-blank",
            inputs={"series": {"0": {"text": ""}}},
        )
    with pytest.raises(ValueError, match="box"):
        _edit(
            base_project,
            tmp_path,
            "multiview.data_overlay",
            instance="readout-box",
            inputs={"series": {"0": 1}},
            params={"box": [0.9, 0.1, 0.3, 0.2]},
        )
