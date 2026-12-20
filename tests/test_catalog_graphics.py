import json
import shutil
import sys
from pathlib import Path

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

GRAPHICS_IDS = {
    "graphics.opening_title",
    "graphics.lower_third",
    "graphics.chapter_card",
    "graphics.tracked_label",
    "graphics.data_counter",
    "graphics.rolling_credits",
}

EXAMPLES = (
    "graphics/opening_title/examples/title.json",
    "graphics/lower_third/examples/name.json",
    "graphics/chapter_card/examples/chapter.json",
    "graphics/tracked_label/examples/manual.json",
    "graphics/data_counter/examples/metric.json",
    "graphics/rolling_credits/examples/credits.json",
)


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
    tokens=None,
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
        tokens=tokens or {},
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


def _keys(picture, channel):
    return [key for key in picture.keys if key.channel == channel]


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def _synthetic_project():
    return Project(
        assets=[Asset(id="bg", kind="solid", solid="#223344")],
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
                                id="shot",
                                asset="bg",
                                span=FrameRange(start=0, end=48),
                            )
                        ],
                    )
                ],
            )
        ],
    )


def _media_project():
    return Project(
        assets=[
            Asset(id="clip", kind="media", path="clip.mkv", duration=1, streams=["video"])
        ],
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
                                id="shot",
                                asset="clip",
                                span=FrameRange(start=0, end=12),
                            )
                        ],
                    )
                ],
            )
        ],
    )


def test_graphics_family_packages_are_complete_and_presets_validate():
    registry = Registry()
    for component in GRAPHICS_IDS:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert manifest.outputs
        assert "default" in manifest.presets
        assert registry.skill(component).startswith(f"# {component}\n")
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


def test_graphics_examples_apply_metadata_and_json_roundtrip(tmp_path):
    for relative in EXAMPLES:
        data, project = _example(relative)
        plan = _apply(data, project, tmp_path)
        _assert_expected(data, plan)
        metadata = plan.instance.metadata
        assert metadata["fallback"] is False
        assert plan.proposal.operations
        assert plan.project.revision == 0
        assert plan.project.model_dump(mode="json") == json.loads(
            plan.project.model_dump_json()
        )
        assert plan.report["instance"]["metadata"] == metadata
        seq = plan.project.sequence("main")
        assert metadata["track"] in {track.id for track in seq.tracks}
        if metadata.get("asset_id") is not None:
            asset = plan.project.asset(metadata["asset_id"])
            assert asset.kind == "card"
            assert metadata["asset_ids"] == [metadata["asset_id"]]
            assert metadata["clip_ids"] == [metadata["clip_id"]]
        else:
            for asset_id in metadata["asset_ids"]:
                assert plan.project.asset(asset_id).kind == "card"
        for asset in plan.project.assets:
            if asset.kind != "card":
                continue
            assert asset.card.lines
            x, y, width, height = asset.card.box
            assert 0 <= x and 0 <= y
            assert x + width <= 1 + 1e-9 and y + height <= 1 + 1e-9
            assert asset.card.padding > 0
        owned_paths = {field.path for field in plan.instance.fields}
        for asset_id in metadata["asset_ids"]:
            assert f"assets/{asset_id}/kind" in owned_paths
        for clip_id in metadata["clip_ids"]:
            assert (
                f"sequences/main/tracks/{metadata['track']}/clips/{clip_id}/picture"
                in owned_paths
            )


def test_overlay_ownership_update_delete_detach_and_cleanup(tmp_path):
    data, project = _example(EXAMPLES[0])
    plan = _apply(data, project, tmp_path)
    assert [track.id for track in plan.project.sequence("main").tracks] == [
        "V1",
        "Graphics",
    ]
    assert [asset.id for asset in plan.project.assets] == ["bg", "title-main-card"]
    clip = _track(plan.project.sequence("main"), "Graphics").clips[0]
    assert clip.id == "title-main-clip"
    assert clip.span == FrameRange(start=0, end=36)
    assert clip.picture.fit == "contain"
    owned = {field.path for field in plan.instance.fields}
    assert "sequences/main/tracks/Graphics/kind" in owned
    assert "assets/title-main-card/card" in owned
    assert "sequences/main/tracks/Graphics/clips/title-main-clip/picture" in owned

    updated = _edit(
        plan.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="update",
        params={
            "title": "Updated Title",
            "subtitle": "Second line",
            "duration_frames": 24,
            "fade_frames": 4,
        },
    )
    assert updated.instance.metadata["title"] == "Updated Title"
    assert updated.instance.metadata["asset_id"] == "title-main-card"
    assert updated.instance.metadata["track"] == "Graphics"
    assert [op.op for op in updated.proposal.operations] == [
        "update_asset",
        "remove",
        "place",
    ]
    seq = updated.project.sequence("main")
    assert [track.id for track in seq.tracks] == ["V1", "Graphics"]
    assert [clip.id for clip in _track(seq, "Graphics").clips] == ["title-main-clip"]
    assert _track(seq, "Graphics").clips[0].span == FrameRange(start=0, end=24)
    updated_asset = updated.project.asset("title-main-card")
    assert any(line.text == "Updated Title" for line in updated_asset.card.lines)
    assert [asset.id for asset in updated.project.assets] == ["bg", "title-main-card"]
    assert updated.report["overrides"] == []

    deleted = _edit(
        updated.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="delete",
    )
    assert [asset.id for asset in deleted.project.assets] == ["bg"]
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert deleted.project.components == ()

    detached = _edit(
        updated.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="detach",
    )
    assert detached.project.components == ()
    detached_seq = detached.project.sequence("main")
    assert [track.id for track in detached_seq.tracks] == ["V1", "Graphics"]
    assert _track(detached_seq, "Graphics").clips[0].id == "title-main-clip"
    assert detached.project.asset("title-main-card").kind == "card"


def test_data_counter_update_removes_stale_assets_and_clips(tmp_path):
    data, project = _example(EXAMPLES[4])
    plan = _apply(data, project, tmp_path)
    assert len(plan.instance.metadata["asset_ids"]) == 4
    assert len(plan.instance.metadata["clip_ids"]) == 4
    assert {asset.id for asset in plan.project.assets} == {
        "bg",
        "counter-main-card-1",
        "counter-main-card-2",
        "counter-main-card-3",
        "counter-main-card-4",
    }

    updated = _edit(
        plan.project,
        tmp_path,
        "graphics.data_counter",
        instance="counter-main",
        action="update",
        params={
            "steps": 2,
            "duration_frames": 12,
            "end_value": 10.0,
            "ease": "linear",
        },
    )
    metadata = updated.instance.metadata
    assert metadata["steps"] == 2
    assert metadata["values"] == [0.0, 10.0]
    assert metadata["texts"] == ["$0", "$10"]
    assert metadata["asset_ids"] == ["counter-main-card-1", "counter-main-card-2"]
    assert metadata["clip_ids"] == ["counter-main-step-1", "counter-main-step-2"]
    assert metadata["step_spans"] == [
        {"start": 0, "end": 6},
        {"start": 6, "end": 12},
    ]
    assert updated.report["overrides"] == []
    assert {asset.id for asset in updated.project.assets} == {
        "bg",
        "counter-main-card-1",
        "counter-main-card-2",
    }
    seq = updated.project.sequence("main")
    assert [track.id for track in seq.tracks] == ["V1", "Graphics"]
    graphics = _track(seq, "Graphics")
    assert [clip.id for clip in graphics.clips] == metadata["clip_ids"]
    assert [(clip.span.start, clip.span.end) for clip in graphics.clips] == [
        (0, 6),
        (6, 12),
    ]
    assert updated.project.asset("counter-main-card-2").card.lines[0].text == "$10"

    deleted = _edit(
        updated.project,
        tmp_path,
        "graphics.data_counter",
        instance="counter-main",
        action="delete",
    )
    assert [asset.id for asset in deleted.project.assets] == ["bg"]
    assert [track.id for track in deleted.project.sequence("main").tracks] == ["V1"]
    assert deleted.project.components == ()


def test_manual_clip_picture_override_survives_reapply_and_resets(tmp_path):
    data, project = _example(EXAMPLES[0])
    plan = _apply(data, project, tmp_path)
    picture_path = "sequences/main/tracks/Graphics/clips/title-main-clip/picture"
    generated = _get(plan.project, picture_path)
    manual_picture = {**generated, "x": 0.58, "y": 0.46}
    manual = _manual(plan.project, picture_path, manual_picture)
    reapply = _edit(
        manual,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="reapply",
    )
    override = next(
        item for item in reapply.report["overrides"] if item["path"] == picture_path
    )
    assert override["restored"] is True
    assert override["generated"]["x"] == 0.5
    assert _get(reapply.project, picture_path)["x"] == 0.58
    clip = _track(reapply.project.sequence("main"), "Graphics").clips[0]
    assert clip.picture.x == 0.58 and clip.picture.y == 0.46

    reset = _edit(
        reapply.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="reset",
        reset=(picture_path,),
    )
    assert reset.report["reset"] == [picture_path]
    assert _get(reset.project, picture_path)["x"] == 0.5
    reset_clip = _track(reset.project.sequence("main"), "Graphics").clips[0]
    assert reset_clip.picture.x == 0.5 and reset_clip.picture.y == 0.5


def test_track_suffix_reuse_and_audio_name_collision(tmp_path):
    data, project = _example(EXAMPLES[0])

    empty_doc = project.model_dump(mode="json")
    empty_doc["sequences"][0]["tracks"].append(
        {"id": "Graphics", "kind": "video", "clips": []}
    )
    empty_project = Project.model_validate(empty_doc)
    reused = _apply(data, empty_project, tmp_path)
    assert reused.instance.metadata["track"] == "Graphics"
    assert reused.instance.metadata["track_created"] is False
    assert [op.op for op in reused.proposal.operations] == ["register", "place"]
    assert _track(reused.project.sequence("main"), "Graphics").clips[0].id == (
        "title-main-clip"
    )
    deleted = _edit(
        reused.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="delete",
    )
    assert [track.id for track in deleted.project.sequence("main").tracks] == [
        "V1",
        "Graphics",
    ]
    assert _track(deleted.project.sequence("main"), "Graphics").clips == ()
    assert [asset.id for asset in deleted.project.assets] == ["bg"]

    occupied_doc = project.model_dump(mode="json")
    occupied_doc["sequences"][0]["tracks"].append(
        {
            "id": "Graphics",
            "kind": "video",
            "clips": [
                {
                    "id": "occupied",
                    "asset": "bg",
                    "span": {"start": 0, "end": 24},
                }
            ],
        }
    )
    occupied_project = Project.model_validate(occupied_doc)
    suffixed = _apply(data, occupied_project, tmp_path)
    assert suffixed.instance.metadata["track"] == "Graphics2"
    assert suffixed.instance.metadata["track_created"] is True
    track_ops = [op for op in suffixed.proposal.operations if op.op == "track"]
    assert len(track_ops) == 1 and track_ops[0].track == "Graphics2"
    seq = suffixed.project.sequence("main")
    assert _track(seq, "Graphics").clips[0].id == "occupied"
    assert _track(seq, "Graphics2").clips[0].id == "title-main-clip"
    deleted_suffix = _edit(
        suffixed.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="delete",
    )
    assert [track.id for track in deleted_suffix.project.sequence("main").tracks] == [
        "V1",
        "Graphics",
    ]
    assert _track(deleted_suffix.project.sequence("main"), "Graphics").clips[0].id == (
        "occupied"
    )

    audio_doc = project.model_dump(mode="json")
    audio_doc["sequences"][0]["tracks"].append(
        {"id": "Graphics", "kind": "audio", "clips": []}
    )
    with pytest.raises(ValueError, match="already an audio track"):
        _apply(data, Project.model_validate(audio_doc), tmp_path)


def test_overlap_and_identifier_collisions_fail_clearly(tmp_path):
    data, project = _example(EXAMPLES[0])
    with pytest.raises(ValueError, match="overlaps existing clip"):
        _apply(
            data,
            project,
            tmp_path,
            selection={"roles": {"graphics": "V1"}},
        )

    clip_doc = project.model_dump(mode="json")
    clip_doc["sequences"][0]["tracks"][0]["clips"][0]["id"] = "title-main-clip"
    clip_doc["sequences"][0]["tracks"][0]["clips"][0]["span"] = {"start": 0, "end": 12}
    with pytest.raises(ValueError, match="already exists on track V1"):
        _apply(data, Project.model_validate(clip_doc), tmp_path)

    asset_doc = project.model_dump(mode="json")
    asset_doc["assets"].append(
        {"id": "title-main-card", "kind": "solid", "solid": "#000000"}
    )
    with pytest.raises(
        ValueError, match="Generated asset ID already exists: title-main-card"
    ):
        _apply(data, Project.model_validate(asset_doc), tmp_path)


def test_title_chapter_lower_and_tracked_animation_keys(tmp_path):
    opening_data, opening_project = _example(EXAMPLES[0])
    plan = _apply(opening_data, opening_project, tmp_path)
    clip = _track(plan.project.sequence("main"), "Graphics").clips[0]
    picture = clip.picture
    assert picture.fit == "contain" and picture.x == 0.5 and picture.y == 0.5
    assert picture.scale == 0.94 and picture.opacity == 0.0
    opacity = _keys(picture, "opacity")
    scale = _keys(picture, "scale")
    assert [key.frame for key in opacity] == [0, 6, 30, 35]
    assert [key.value for key in opacity] == [0.0, 1.0, 1.0, 0.0]
    assert [key.ease for key in opacity] == ["out", "linear", "in", "linear"]
    assert [key.frame for key in scale] == [0, 35]
    assert [key.value for key in scale] == [0.94, 1.0]
    assert [key.ease for key in scale] == ["smooth", "linear"]
    assert picture.at("opacity", 0, picture.opacity) == 0.0
    assert picture.at("opacity", 6, picture.opacity) == 1.0
    assert picture.at("opacity", 35, picture.opacity) == 0.0
    assert picture.at("scale", 0, picture.scale) == pytest.approx(0.94)
    assert picture.at("scale", 35, picture.scale) == pytest.approx(1.0)

    nofade = _apply(
        opening_data,
        opening_project,
        tmp_path,
        params={
            "title": "Instant",
            "subtitle": "",
            "kicker": "",
            "start_frame": 0,
            "duration_frames": 24,
            "fade_frames": 0,
            "scale_start": 0.99,
            "scale_end": 1.0,
            "ease": "linear",
        },
    )
    assert nofade.instance.metadata["key_count"] == 2
    nofade_clip = _track(nofade.project.sequence("main"), "Graphics").clips[0]
    assert nofade_clip.span == FrameRange(start=0, end=24)
    assert nofade_clip.picture.opacity == 1.0
    assert _keys(nofade_clip.picture, "opacity") == []
    assert [key.frame for key in _keys(nofade_clip.picture, "scale")] == [0, 23]

    lower_data, lower_project = _example(EXAMPLES[1])
    lower_plan = _apply(lower_data, lower_project, tmp_path)
    lower_clip = _track(lower_plan.project.sequence("main"), "Graphics").clips[0]
    lower_picture = lower_clip.picture
    assert lower_picture.fit == "contain"
    assert lower_picture.x == 0.5 and lower_picture.y == 0.5
    assert lower_picture.scale == 1.0 and lower_picture.opacity == 0.0
    xkeys = _keys(lower_picture, "x")
    okeys = _keys(lower_picture, "opacity")
    assert [key.frame for key in xkeys] == [0, 6]
    assert [round(key.value, 6) for key in xkeys] == [0.32, 0.5]
    assert [key.ease for key in xkeys] == ["out", "linear"]
    assert [key.frame for key in okeys] == [0, 4, 20, 23]
    assert [key.value for key in okeys] == [0.0, 1.0, 1.0, 0.0]
    assert lower_picture.at("x", 0, lower_picture.x) == pytest.approx(0.32)
    assert lower_picture.at("x", 6, lower_picture.x) == pytest.approx(0.5)
    assert lower_picture.at("opacity", 0, lower_picture.opacity) == 0.0
    assert lower_picture.at("opacity", 4, lower_picture.opacity) == 1.0
    assert lower_picture.at("opacity", 23, lower_picture.opacity) == 0.0

    chapter_data, chapter_project = _example(EXAMPLES[2])
    chapter_plan = _apply(chapter_data, chapter_project, tmp_path)
    chapter_clip = _track(chapter_plan.project.sequence("main"), "Graphics").clips[0]
    chapter_picture = chapter_clip.picture
    assert chapter_picture.fit == "contain"
    assert chapter_picture.x == 0.5 and chapter_picture.y == 0.5
    assert chapter_picture.scale == 0.95 and chapter_picture.opacity == 0.0
    scale = _keys(chapter_picture, "scale")
    opacity = _keys(chapter_picture, "opacity")
    assert [key.frame for key in scale] == [0, 47]
    assert [key.value for key in scale] == [0.95, 1.0]
    assert [key.frame for key in opacity] == [0, 8, 40, 47]
    assert [key.value for key in opacity] == [0.0, 1.0, 1.0, 0.0]
    assert chapter_picture.at("scale", 0, chapter_picture.scale) == pytest.approx(0.95)
    assert chapter_picture.at("scale", 47, chapter_picture.scale) == pytest.approx(1.0)

    tracked_data, tracked_project = _example(EXAMPLES[3])
    tracked_plan = _apply(tracked_data, tracked_project, tmp_path)
    tracked_clip = _track(tracked_plan.project.sequence("main"), "Graphics").clips[0]
    tracked_picture = tracked_clip.picture
    assert tracked_picture.fit == "contain"
    assert tracked_picture.x == pytest.approx(0.4)
    assert tracked_picture.y == pytest.approx(0.3)
    assert tracked_picture.scale == 1.0 and tracked_picture.opacity == 1.0
    keys = list(tracked_picture.keys)
    assert [(key.channel, key.frame) for key in keys] == [
        ("x", 0),
        ("y", 0),
        ("x", 47),
        ("y", 47),
    ]
    assert [round(key.value, 6) for key in keys] == [0.4, 0.3, 0.6, 0.25]
    assert tracked_picture.at("x", 0, tracked_picture.x) == pytest.approx(0.4)
    assert tracked_picture.at("x", 47, tracked_picture.x) == pytest.approx(0.6)
    assert tracked_picture.at("y", 0, tracked_picture.y) == pytest.approx(0.3)
    assert tracked_picture.at("y", 47, tracked_picture.y) == pytest.approx(0.25)


def test_graphics_tokens_font_precedence_and_bad_fonts(tmp_path):
    data, project = _example(EXAMPLES[0])
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    source = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    for name in ("brand.ttf", "override.ttf"):
        if source.is_file():
            shutil.copyfile(source, fonts / name)
        else:
            (fonts / name).write_bytes(b"font placeholder")
    (tmp_path / "STUDIO.md").write_text(
        json.dumps(
            {
                "brand": {"text": "#112233"},
                "graphics": {
                    "subtitle_color": "#445566",
                    "font_file": "fonts/brand.ttf",
                },
            }
        ),
        encoding="utf8",
    )
    studio = _apply(data, project, tmp_path)
    assert studio.report["tokens"]["brand.text"] == "#112233"
    assert studio.report["tokens"]["graphics.subtitle_color"] == "#445566"
    assert studio.instance.metadata["font_file"] == "fonts/brand.ttf"
    asset = studio.project.asset("title-main-card")
    lines = {line.text: line for line in asset.card.lines}
    assert lines["Open Scissors"].color == "#112233"
    assert lines["Native motion, cut with care"].color == "#445566"
    assert lines["STUDIO PREVIEW"].color == "#FFD166"
    assert all(line.font_file == "fonts/brand.ttf" for line in asset.card.lines)

    branded = _apply(
        data,
        project,
        tmp_path,
        tokens={
            "graphics.title_color": "#0000FF",
            "graphics.subtitle_color": "#010203",
            "type.font_file": "fonts/override.ttf",
        },
    )
    assert branded.report["tokens"]["graphics.title_color"] == "#0000FF"
    assert branded.report["tokens"]["graphics.subtitle_color"] == "#010203"
    assert branded.instance.metadata["font_file"] == "fonts/override.ttf"
    branded_asset = branded.project.asset("title-main-card")
    branded_lines = {line.text: line for line in branded_asset.card.lines}
    assert branded_lines["Open Scissors"].color == "#0000FF"
    assert branded_lines["Native motion, cut with care"].color == "#010203"
    assert all(
        line.font_file == "fonts/override.ttf" for line in branded_asset.card.lines
    )

    fallback = _apply(
        data, project, tmp_path, tokens={"graphics.font_file": ""}
    )
    assert fallback.instance.metadata["font_file"] is None
    fallback_asset = fallback.project.asset("title-main-card")
    assert all(line.font_file is None for line in fallback_asset.card.lines)

    with pytest.raises(ValueError, match="existing font file inside the project"):
        _apply(
            data, project, tmp_path, tokens={"type.font_file": "fonts/missing.ttf"}
        )
    with pytest.raises(ValueError, match="existing font file inside the project"):
        _apply(
            data, project, tmp_path, tokens={"type.font_file": "../outside.ttf"}
        )
    with pytest.raises(ValueError, match="must be a string"):
        _apply(data, project, tmp_path, tokens={"graphics.title_color": 123})
    with pytest.raises(ValueError, match="HTML color name"):
        _apply(
            data, project, tmp_path, tokens={"graphics.title_color": "not-a-color"}
        )


def test_tracked_label_loss_and_empty_tracking_fallback(tmp_path, monkeypatch):
    registry = Registry(tmp_path)
    builder = registry.load_builder("graphics.tracked_label")
    module = sys.modules[builder.__module__]
    calls = []

    def fake_track(ctx, target_track, target_clip, region, step, weighting):
        calls.append(
            (target_track.id, target_clip.id, tuple(region), step, weighting)
        )
        return (
            [(0, 0.4, 0.5), (1, 0.42, 0.5), (2, 0.44, 0.5)],
            {
                "lost_at": 3,
                "segments": [
                    {
                        "start": target_clip.span.start,
                        "end": 3,
                        "requested_end": target_clip.span.end,
                        "lost_at": 3,
                        "resumed": False,
                        "anchor_box": [0.3, 0.3, 0.2, 0.2],
                        "keys": 6,
                    }
                ],
                "operations": [],
                "resumed": [],
                "weighting": weighting,
                "scale": False,
            },
        )

    monkeypatch.setattr(module, "track_clip_centers", fake_track)
    plan = _edit(
        _media_project(),
        tmp_path,
        "graphics.tracked_label",
        instance="label-loss",
        selection={"clips": ["shot"]},
        params={
            "label": "Presenter",
            "sublabel": "",
            "offset_x": 0.0,
            "offset_y": -0.2,
            "sampling_step": 1,
            "weighting": "uniform",
        },
        action="apply",
    )
    assert calls == [("V1", "shot", (0.35, 0.2, 0.3, 0.4), 1, "uniform")]
    metadata = plan.instance.metadata
    assert metadata["fallback"] is True
    assert metadata["lost_at"] == 3
    assert metadata["point_source"] == "tracking"
    assert metadata["point_count"] == 3
    assert metadata["key_count"] == 6
    assert metadata["span"] == {"start": 0, "end": 3}
    assert metadata["segments"][0]["end"] == 3
    assert metadata["track"] == "Graphics" and metadata["track_created"] is True
    clip = _track(plan.project.sequence("main"), "Graphics").clips[0]
    assert clip.span == FrameRange(start=0, end=3)
    assert [key.frame for key in _keys(clip.picture, "x")] == [0, 1, 2]
    hint = next(hint for hint in plan.proposal.hints if hint.kind == "fallback")
    assert hint.fallback is True
    assert "lost at frame 3" in hint.reason

    def fake_empty(ctx, target_track, target_clip, region, step, weighting):
        return [], {"lost_at": 0, "segments": [], "operations": []}

    monkeypatch.setattr(module, "track_clip_centers", fake_empty)
    empty = _edit(
        _media_project(),
        tmp_path,
        "graphics.tracked_label",
        instance="label-empty",
        selection={"clips": ["shot"]},
        params={"label": "Presenter"},
        action="apply",
    )
    assert empty.proposal.operations == ()
    assert empty.proposal.generated == ()
    metadata = empty.instance.metadata
    assert metadata["fallback"] is True
    assert metadata["point_count"] == 0
    assert metadata["key_count"] == 0
    assert metadata["lost_at"] == 0
    assert metadata["track"] is None and metadata["clip_ids"] == []
    assert metadata["asset_ids"] == []
    hint = next(hint for hint in empty.proposal.hints if hint.kind == "fallback")
    assert hint.fallback is True and "No tracking points" in hint.reason
    assert [track.id for track in empty.project.sequence("main").tracks] == ["V1"]


def test_tracked_label_errors_and_update_reuses_stored_points(tmp_path):
    data, project = _example(EXAMPLES[3])
    with pytest.raises(ValueError, match="recorded media clip"):
        _apply(data, project, tmp_path, inputs={})
    with pytest.raises(ValueError, match="must be a non-empty list"):
        _apply(data, project, tmp_path, inputs={"track": []})
    with pytest.raises(ValueError, match="duplicate frame"):
        _apply(
            data,
            project,
            tmp_path,
            inputs={
                "track": [
                    {"frame": 0, "x": 0.4, "y": 0.5},
                    {"frame": 0, "x": 0.5, "y": 0.5},
                ]
            },
        )
    with pytest.raises(ValueError, match="clip-local"):
        _apply(
            data,
            project,
            tmp_path,
            inputs={"track": [{"frame": 48, "x": 0.4, "y": 0.5}]},
        )

    plan = _apply(data, project, tmp_path)
    updated = _edit(
        plan.project,
        tmp_path,
        "graphics.tracked_label",
        instance="tracked-main",
        action="update",
        params={"offset_y": 0.1},
    )
    assert updated.instance.metadata["point_source"] == "manual"
    assert updated.instance.metadata["track_points"] == (
        plan.instance.metadata["track_points"]
    )
    assert updated.instance.metadata["offset"] == [0.0, 0.1]
    clip = _track(updated.project.sequence("main"), "Graphics").clips[0]
    assert clip.span == FrameRange(start=0, end=48)
    ykeys = _keys(clip.picture, "y")
    assert [key.frame for key in ykeys] == [0, 47]
    assert ykeys[0].value == pytest.approx(0.6)
    assert ykeys[1].value == pytest.approx(0.55)


def test_data_counter_eased_steps_formatting_assets_and_validation(tmp_path):
    project = _synthetic_project()
    plan = _edit(
        project,
        tmp_path,
        "graphics.data_counter",
        instance="counter-ease",
        params={
            "start_value": 1000.0,
            "end_value": 2000.0,
            "steps": 3,
            "prefix": "$",
            "suffix": " pts",
            "label": "Score",
            "decimals": 1,
            "grouping": True,
            "start_frame": 0,
            "duration_frames": 10,
            "ease": "in",
        },
        action="apply",
    )
    metadata = plan.instance.metadata
    assert metadata["fallback"] is False
    assert metadata["steps"] == 3
    assert metadata["values"] == [1000.0, 1125.0, 2000.0]
    assert metadata["texts"] == ["$1,000.0 pts", "$1,125.0 pts", "$2,000.0 pts"]
    assert metadata["step_spans"] == [
        {"start": 0, "end": 4},
        {"start": 4, "end": 7},
        {"start": 7, "end": 10},
    ]
    assert metadata["asset_ids"] == [
        "counter-ease-card-1",
        "counter-ease-card-2",
        "counter-ease-card-3",
    ]
    assert metadata["clip_ids"] == [
        "counter-ease-step-1",
        "counter-ease-step-2",
        "counter-ease-step-3",
    ]
    assert metadata["track"] == "Graphics" and metadata["track_created"] is True
    assert metadata["key_count"] == 0
    op_names = [op.op for op in plan.proposal.operations]
    assert op_names.count("register") == 3
    assert op_names.count("track") == 1
    assert op_names.count("place") == 3
    seq = plan.project.sequence("main")
    assert {asset.id for asset in plan.project.assets} == {
        "bg",
        "counter-ease-card-1",
        "counter-ease-card-2",
        "counter-ease-card-3",
    }
    graphics = _track(seq, "Graphics")
    assert [(clip.span.start, clip.span.end) for clip in graphics.clips] == [
        (0, 4),
        (4, 7),
        (7, 10),
    ]
    for index, clip in enumerate(graphics.clips):
        asset = plan.project.asset(metadata["asset_ids"][index])
        assert asset.kind == "card"
        assert asset.card.lines[0].text == metadata["texts"][index]
        assert asset.card.lines[1].text == "Score"
        assert clip.id == metadata["clip_ids"][index]
        assert clip.asset == metadata["asset_ids"][index]
        assert clip.picture.fit == "contain"
        assert clip.picture.keys == ()
        assert clip.picture.x == 0.5 and clip.picture.y == 0.5

    single = _edit(
        project,
        tmp_path,
        "graphics.data_counter",
        instance="counter-one",
        params={
            "start_value": 1200.0,
            "end_value": 1234.0,
            "steps": 1,
            "prefix": "",
            "suffix": "",
            "label": "",
            "decimals": 0,
            "grouping": False,
            "start_frame": 0,
            "duration_frames": 2,
            "ease": "smooth",
        },
        action="apply",
    )
    assert single.instance.metadata["values"] == [1234.0]
    assert single.instance.metadata["texts"] == ["1234"]
    assert single.instance.metadata["step_spans"] == [{"start": 0, "end": 2}]

    with pytest.raises(ValueError, match="exceeds the overlay span"):
        _edit(
            project,
            tmp_path,
            "graphics.data_counter",
            instance="counter-too-many",
            params={"steps": 5, "duration_frames": 4},
            action="apply",
        )


def test_rolling_credits_transparent_motion_and_validation(tmp_path):
    data, project = _example(EXAMPLES[5])
    plan = _apply(data, project, tmp_path)
    _assert_expected(data, plan)
    asset = plan.project.asset("credits-main-card")
    assert asset.kind == "card"
    assert asset.card.fill == "#00000000"
    line = asset.card.lines[0]
    assert line.text.split("\n") == [
        "Director",
        "Ada Lovelace",
        "",
        "Camera",
        "Grace Hopper",
    ]
    assert line.align == "center" and line.weight == "regular"
    clip = _track(plan.project.sequence("main"), "Graphics").clips[0]
    picture = clip.picture
    assert picture.fit == "contain"
    assert picture.x == 0.5 and picture.y == 1.5 and picture.opacity == 1.0
    assert [
        (key.channel, key.frame, key.value, key.ease) for key in picture.keys
    ] == [
        ("y", 0, 1.5, "linear"),
        ("y", 47, -0.5, "linear"),
    ]
    assert picture.at("y", 0, picture.y) == 1.5
    assert picture.at("y", 47, picture.y) == -0.5
    assert picture.at("y", 24, picture.y) == pytest.approx(1.5 - 2.0 * 24 / 47)

    with pytest.raises(ValueError, match="start_y must be greater than end_y"):
        _apply(
            data,
            project,
            tmp_path,
            params={"start_y": -0.5, "end_y": 0.5},
        )
    with pytest.raises(ValueError, match="fade_frames=5 requires a credits span"):
        _apply(
            data,
            project,
            tmp_path,
            params={"lines": ["A"], "duration_frames": 10, "fade_frames": 5},
        )
    empty = _apply(
        data, project, tmp_path, params={"lines": ["", "   "]}
    )
    assert empty.proposal.operations == ()
    assert empty.proposal.generated == ()
    metadata = empty.instance.metadata
    assert metadata["fallback"] is True
    assert metadata["line_count"] == 0 and metadata["nonempty_lines"] == 0
    assert metadata["key_count"] == 0
    hint = next(hint for hint in empty.proposal.hints if hint.kind == "fallback")
    assert hint.fallback is True and "No credit lines" in hint.reason
    assert [asset.id for asset in empty.project.assets] == ["bg"]
    assert [track.id for track in empty.project.sequence("main").tracks] == ["V1"]
    with pytest.raises(ValueError, match="500 characters or fewer"):
        _apply(data, project, tmp_path, params={"lines": ["x" * 501]})
    with pytest.raises(ValueError, match="at most 200 lines"):
        _apply(data, project, tmp_path, params={"lines": ["x"] * 201})


def test_empty_text_fallbacks_update_cleanup_and_timing_validation(tmp_path):
    opening_data, opening_project = _example(EXAMPLES[0])
    fallback = _apply(
        opening_data,
        opening_project,
        tmp_path,
        params={"title": " ", "subtitle": "", "kicker": ""},
    )
    assert fallback.proposal.operations == ()
    assert fallback.proposal.generated == ()
    assert fallback.instance.metadata["fallback"] is True
    assert fallback.instance.metadata["track"] is None
    assert fallback.instance.metadata["key_count"] == 0
    hint = next(hint for hint in fallback.proposal.hints if hint.kind == "fallback")
    assert hint.fallback is True and "No title, subtitle or kicker" in hint.reason
    assert [track.id for track in fallback.project.sequence("main").tracks] == ["V1"]
    assert [asset.id for asset in fallback.project.assets] == ["bg"]

    lower_data, lower_project = _example(EXAMPLES[1])
    lower_fallback = _apply(
        lower_data,
        lower_project,
        tmp_path,
        params={"name": "   ", "role": ""},
    )
    assert lower_fallback.proposal.operations == ()
    assert lower_fallback.instance.metadata["fallback"] is True
    hint = next(
        hint for hint in lower_fallback.proposal.hints if hint.kind == "fallback"
    )
    assert hint.fallback is True and "No name or role" in hint.reason
    with pytest.raises(ValueError, match="slide_frames=10 must be shorter"):
        _apply(
            lower_data,
            lower_project,
            tmp_path,
            params={
                "name": "Ada",
                "role": "",
                "start_frame": 0,
                "duration_frames": 10,
                "slide_frames": 10,
                "fade_frames": 0,
            },
        )
    with pytest.raises(ValueError, match="fade_frames=5 requires a lower third span"):
        _apply(
            lower_data,
            lower_project,
            tmp_path,
            params={
                "name": "Ada",
                "role": "",
                "start_frame": 0,
                "duration_frames": 10,
                "slide_frames": 0,
                "fade_frames": 5,
            },
        )

    chapter_data, chapter_project = _example(EXAMPLES[2])
    chapter_fallback = _apply(
        chapter_data,
        chapter_project,
        tmp_path,
        params={"number": "", "title": "  ", "subtitle": ""},
    )
    assert chapter_fallback.proposal.operations == ()
    assert chapter_fallback.instance.metadata["fallback"] is True
    hint = next(
        hint
        for hint in chapter_fallback.proposal.hints
        if hint.kind == "fallback"
    )
    assert hint.fallback is True
    assert "No chapter number, title or subtitle" in hint.reason
    with pytest.raises(ValueError, match="fade_frames=5 requires a chapter card span"):
        _apply(
            chapter_data,
            chapter_project,
            tmp_path,
            params={"title": "X", "duration_frames": 10, "fade_frames": 5},
        )

    tracked_data, tracked_project = _example(EXAMPLES[3])
    tracked_fallback = _apply(
        tracked_data,
        tracked_project,
        tmp_path,
        params={"label": " ", "sublabel": ""},
    )
    assert tracked_fallback.proposal.operations == ()
    assert tracked_fallback.instance.metadata["fallback"] is True
    hint = next(
        hint
        for hint in tracked_fallback.proposal.hints
        if hint.kind == "fallback"
    )
    assert hint.fallback is True and "No label or sublabel" in hint.reason

    valid = _apply(opening_data, opening_project, tmp_path)
    cleared = _edit(
        valid.project,
        tmp_path,
        "graphics.opening_title",
        instance="title-main",
        action="update",
        params={"title": "", "subtitle": "", "kicker": ""},
    )
    assert cleared.proposal.operations == ()
    assert cleared.instance.metadata["fallback"] is True
    assert [track.id for track in cleared.project.sequence("main").tracks] == ["V1"]
    assert [asset.id for asset in cleared.project.assets] == ["bg"]
    assert cleared.project.components[0].metadata["fallback"] is True

    with pytest.raises(ValueError, match="fade_frames=5 requires an opening title span"):
        _apply(
            opening_data,
            opening_project,
            tmp_path,
            params={
                "title": "Short",
                "subtitle": "",
                "kicker": "",
                "start_frame": 0,
                "duration_frames": 10,
                "fade_frames": 5,
            },
        )
    single_fade = _apply(
        opening_data,
        opening_project,
        tmp_path,
        params={
            "title": "One frame fade",
            "subtitle": "",
            "kicker": "",
            "start_frame": 0,
            "duration_frames": 24,
            "fade_frames": 1,
        },
    )
    single_clip = _track(single_fade.project.sequence("main"), "Graphics").clips[0]
    single_keys = _keys(single_clip.picture, "opacity")
    assert [key.frame for key in single_keys] == [0, 1, 22, 23]
    assert [key.value for key in single_keys] == [0.0, 1.0, 1.0, 0.0]
    assert single_clip.picture.at("opacity", 0, 0.0) == 0.0
    assert single_clip.picture.at("opacity", 23, 0.0) == 0.0
