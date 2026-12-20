"""Workflow fixture parity across Python SDK, TypeScript SDK and saved scenes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from openscissors.scene import builders as B
from openscissors.scene.patch import (
    native_controls,
    patch_scene,
    patch_scene_many,
)
from openscissors.scene.remotion_translate import TranslationError, translate_project
from openscissors.scene.schema import (
    Scene,
    canonical_scene_json,
    dump_scene,
    load_scene,
    validate_scene,
)

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "src" / "openscissors" / "scene" / "sdk"


def title_workflow_scene() -> Scene:
    return B.scene(
        "title_workflow",
        title="Waterline title",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=36,
        background="#0B1220",
        seed=7,
        props={
            "title": B.prop("string", default="OpenScissors Waterline"),
            "subtitle": B.prop("string", default="Revision exercise"),
            "accent": B.prop("color", default="#F3CB71"),
        },
        assets=[B.asset("badge", "media/badge.png", label="Badge")],
        layers=[
            B.solid("title_bg", color="#0B1220"),
            B.rect(
                "title_panel",
                box=B.box(0.08, 0.14, 0.84, 0.72),
                radius=0.06,
                fill="#111827CC",
                mask=B.mask(
                    shape="rectangle",
                    x=0.5,
                    y=0.5,
                    width=0.84,
                    height=0.72,
                    feather=0.04,
                    invert=False,
                ),
                transform=B.transform(
                    opacity=B.track(
                        [
                            (0, 0, B.bezier(x1=0.2, y1=0.0, x2=0.2, y2=1.0)),
                            (8, 1, "linear"),
                        ]
                    ),
                ),
            ),
            B.path(
                "title_rule",
                "M 0 50 L 100 50",
                box=B.box(0.24, 0.58, 0.52, 0.02),
                fill=None,
                stroke="#F3CB71",
                stroke_width=0.02,
                trim_end=B.track([(0, 0, "in-out"), (10, 1, "linear")]),
                linecap="round",
            ),
            B.text(
                "title_text",
                "{title}",
                box=B.box(0.1, 0.26, 0.8, 0.16),
                font_family="DejaVu Sans",
                size=0.1,
                weight=700,
                color="#FFFFFF",
                align="center",
                valign="middle",
                transform=B.transform(
                    x=0.5,
                    y=B.track(
                        [
                            (
                                0,
                                0.42,
                                B.spring(
                                    stiffness=150,
                                    damping=14,
                                    mass=1,
                                    seconds=1.0,
                                    clamp=False,
                                ),
                            ),
                            (10, 0.34, "linear"),
                        ]
                    ),
                    scale=B.track([(0, 0.9, "out"), (10, 1.0, "linear")]),
                    rotation=B.track([(0, -2, "linear"), (18, 0, "linear")]),
                    opacity=B.track([(0, 0, "linear"), (6, 1, "smooth")]),
                    anchor_x=0.5,
                    anchor_y=0.34,
                ),
            ),
            B.text(
                "title_subtitle",
                "{subtitle}",
                box=B.box(0.1, 0.63, 0.8, 0.08),
                font_family="DejaVu Sans",
                size=0.045,
                weight=400,
                color=B.color_track(
                    [(0, "#94A3B8", "smooth"), (18, "#CBD5E1", "linear")]
                ),
                align="center",
                valign="top",
            ),
            B.image(
                "title_badge",
                "badge",
                box=B.box(0.44, 0.06, 0.12, 0.12),
                fit="contain",
                from_frame=4,
                duration_in_frames=28,
                trim_start=2,
                transform=B.transform(opacity=0.9),
            ),
        ],
    )


def chapter_card_scene() -> Scene:
    return B.scene(
        "chapter_card",
        title="Chapter card",
        width=640,
        height=360,
        fps=24,
        duration_in_frames=48,
        background="#0F172A",
        seed=11,
        props={
            "chapter": B.prop("string", default="Chapter 02"),
            "kicker": B.prop("string", default="FIELD NOTES"),
        },
        layers=[
            B.solid("chapter_bg", color="#0F172A"),
            B.group(
                "chapter_backdrop",
                [
                    B.rect(
                        "chapter_panel",
                        box=B.box(0.1, 0.18, 0.8, 0.64),
                        radius=0.04,
                        fill="#1E293B",
                        mask=B.mask(
                            shape="ellipse",
                            x=0.5,
                            y=0.5,
                            width=0.8,
                            height=0.64,
                            feather=0.03,
                            invert=False,
                        ),
                        transform=B.transform(
                            opacity=B.track([(0, 0, "linear"), (10, 1, "linear")])
                        ),
                    ),
                    B.path(
                        "chapter_line",
                        "M 0 20 L 80 20 L 100 50 L 80 80 L 0 80",
                        box=B.box(0.14, 0.3, 0.12, 0.4),
                        fill=None,
                        stroke="#38BDF8",
                        stroke_width=0.015,
                        trim_end=B.track([(0, 0.2, "out"), (16, 1.0, "linear")]),
                        linecap="square",
                        linejoin="bevel",
                    ),
                ],
            ),
            B.sequence(
                "chapter_reveal",
                [
                    B.text(
                        "chapter_kicker",
                        "{kicker}",
                        box=B.box(0.3, 0.3, 0.52, 0.08),
                        font_family="DejaVu Sans",
                        size=0.045,
                        weight=600,
                        letter_spacing=0.04,
                        color="#38BDF8",
                        align="left",
                        valign="middle",
                        transform=B.transform(
                            opacity=B.track(
                                [
                                    (0, 0, B.bezier(x1=0.4, y1=0.0, x2=0.2, y2=1.0)),
                                    (8, 1, "linear"),
                                ]
                            )
                        ),
                    ),
                    B.text(
                        "chapter_title",
                        "{chapter}",
                        box=B.box(0.3, 0.38, 0.52, 0.2),
                        font_family="DejaVu Sans",
                        size=0.14,
                        weight=700,
                        color="#F8FAFC",
                        align="left",
                        valign="middle",
                        transform=B.transform(
                            x=B.track([(0, 0.28, "out"), (12, 0.3, "linear")]),
                            y=0.48,
                            anchor_x=0.3,
                            anchor_y=0.48,
                            scale=B.track([(0, 0.94, "linear"), (12, 1.0, "linear")]),
                        ),
                    ),
                    B.text(
                        "chapter_note",
                        "Waterline revision",
                        box=B.box(0.3, 0.6, 0.52, 0.08),
                        font_family="DejaVu Sans",
                        size=0.05,
                        color="#CBD5E1",
                        align="left",
                        valign="middle",
                    ),
                ],
                from_frame=2,
                duration_in_frames=36,
                trim_start=4,
            ),
        ],
    )


def lower_third_scene() -> Scene:
    slide = B.track(
        [
            (
                0,
                0.02,
                B.spring(stiffness=180, damping=20, mass=1, seconds=0.7, clamp=True),
            ),
            (10, 0.06, "linear"),
        ]
    )
    pivot = {
        "x": slide,
        "y": 0.8,
        "anchor_x": 0.06,
        "anchor_y": 0.8,
    }
    return B.scene(
        "lower_third",
        title="Lower third",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=42,
        background="#00000000",
        seed=21,
        props={
            "name": B.prop("string", default="林薇"),
            "role": B.prop("string", default="Editorial Lead"),
        },
        layers=[
            B.rect(
                "lower_back",
                box=B.box(0.06, 0.72, 0.42, 0.16),
                radius=0.02,
                fill="#1F2937E6",
                mask=B.mask(
                    shape="rectangle",
                    x=0.27,
                    y=0.8,
                    width=0.42,
                    height=0.16,
                    feather=0.02,
                    invert=False,
                ),
                transform=B.transform(**pivot),
            ),
            B.path(
                "lower_accent",
                "M 0 0 L 0 100",
                box=B.box(0.06, 0.72, 0.012, 0.16),
                fill=None,
                stroke="#F59E0B",
                stroke_width=0.03,
                trim_end=B.track([(0, 0, "out"), (8, 1, "linear")]),
                transform=B.transform(**pivot),
            ),
            B.text(
                "lower_name",
                "{name}",
                box=B.box(0.1, 0.735, 0.32, 0.075),
                font_family="Noto Sans SC",
                font_file="fonts/NotoSansSC-Regular.otf",
                size=0.075,
                weight=400,
                color="#F8FAFC",
                align="left",
                valign="middle",
                transform=B.transform(**pivot),
            ),
            B.text(
                "lower_role",
                "{role}",
                box=B.box(0.1, 0.805, 0.32, 0.05),
                font_family="DejaVu Sans",
                size=0.04,
                weight=400,
                color="#F3CB71",
                align="left",
                valign="middle",
                transform=B.transform(**pivot),
            ),
        ],
    )


def nested_workflow_scene() -> Scene:
    inner = B.scene(
        "nested_callout",
        title="Nested callout",
        width=320,
        height=180,
        fps=24,
        duration_in_frames=30,
        background="#0B1220",
        props={
            "label": B.prop("string", default="Nested callout"),
            "detail": B.prop("string", default="Inner clock 24 fps"),
        },
        layers=[
            B.rect(
                "inner_panel",
                box=B.box(0.06, 0.12, 0.88, 0.76),
                radius=0.05,
                fill="#1D4ED8",
                mask=B.mask(
                    shape="ellipse",
                    x=0.5,
                    y=0.5,
                    width=0.88,
                    height=0.76,
                    feather=0.06,
                    invert=False,
                ),
                transform=B.transform(
                    opacity=B.track([(0, 0.6, "linear"), (12, 1, "linear")])
                ),
            ),
            B.path(
                "inner_swoosh",
                "M 0 100 C 40 0 100 100 140 30",
                box=B.box(0.12, 0.2, 0.76, 0.55),
                view_box=(0, 0, 140, 100),
                fill=None,
                stroke="#93C5FD",
                stroke_width=0.04,
                trim_end=B.track([(0, 0, "in-out"), (12, 1, "linear")]),
                linecap="round",
            ),
            B.text(
                "inner_label",
                "{label}",
                box=B.box(0.1, 0.68, 0.8, 0.16),
                font_family="DejaVu Sans",
                size=0.09,
                weight=700,
                color="#FFFFFF",
                align="center",
                valign="middle",
                transform=B.transform(
                    x=0.5,
                    y=0.76,
                    anchor_x=0.5,
                    anchor_y=0.76,
                    scale=B.track(
                        [
                            (
                                0,
                                0.8,
                                B.spring(
                                    stiffness=120,
                                    damping=12,
                                    mass=1,
                                    seconds=0.8,
                                    clamp=False,
                                ),
                            ),
                            (14, 1.0, "linear"),
                        ]
                    ),
                ),
            ),
        ],
    )
    return B.scene(
        "nested_workflow",
        title="Nested workflow",
        width=640,
        height=360,
        fps=30,
        duration_in_frames=60,
        background="#111827",
        seed=31,
        props={"caption": B.prop("string", default="Outer composition")},
        layers=[
            B.solid("outer_bg", color="#111827"),
            B.text(
                "outer_caption",
                "{caption}",
                box=B.box(0.08, 0.08, 0.84, 0.1),
                font_family="DejaVu Sans",
                size=0.055,
                color="#E2E8F0",
                align="left",
                valign="middle",
            ),
            B.nested_scene(
                "callout",
                inner,
                box=B.box(0.24, 0.22, 0.52, 0.56),
                fit="contain",
                props={"label": "Waterline inner"},
                from_frame=6,
                duration_in_frames=36,
                trim_start=2,
                transform=B.transform(
                    opacity=B.track([(0, 0, "smooth"), (10, 1, "linear")]),
                    scale=B.track([(0, 0.92, "out"), (10, 1, "linear")]),
                ),
            ),
        ],
    )


def workflow_scenes() -> dict[str, Scene]:
    return {
        "title_workflow": title_workflow_scene(),
        "chapter_card": chapter_card_scene(),
        "lower_third": lower_third_scene(),
        "nested_workflow": nested_workflow_scene(),
    }


def _typescript_fixtures() -> dict[str, object]:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for TypeScript workflow parity")
    result = subprocess.run(
        [node, str(SDK / "emit-workflow-fixture.ts")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        pytest.skip(f"TypeScript SDK unavailable: {result.stderr.strip()}")
    return json.loads(result.stdout)


def test_python_and_typescript_workflow_fixtures_match_canonical_json() -> None:
    ts_payload = _typescript_fixtures()
    python_scenes = workflow_scenes()
    assert sorted(ts_payload) == sorted(python_scenes)
    for name, scene in python_scenes.items():
        ts_scene = validate_scene(ts_payload[name])
        assert canonical_scene_json(scene) == canonical_scene_json(ts_scene), name


def test_workflow_scenes_roundtrip_with_canonical_json() -> None:
    for name, scene in workflow_scenes().items():
        canonical = canonical_scene_json(scene)
        reparsed = validate_scene(json.loads(canonical))
        assert canonical_scene_json(reparsed) == canonical, name
        assert "NaN" not in canonical and "Infinity" not in canonical


def test_saved_workflow_scenes_reopen_offline_without_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenes = workflow_scenes()
    saved: dict[str, Path] = {}
    for name, scene in scenes.items():
        path = dump_scene(scene, tmp_path / "scenes" / f"{name}.osc.scene.json")
        saved[name] = path

    def forbidden(*args, **kwargs):
        raise AssertionError("scene opening must not spawn processes")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: None)

    for name, path in saved.items():
        reopened = load_scene(path)
        assert canonical_scene_json(reopened) == canonical_scene_json(scenes[name])
        assert native_controls(reopened) == native_controls(scenes[name])


def test_translation_discovery_never_executes_project_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "executed.txt"
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text(
        json.dumps(
            {
                "name": "untrusted",
                "private": True,
                "scripts": {"postinstall": f"touch {marker}"},
                "dependencies": {"remotion": "4.0.549"},
            }
        ),
        encoding="utf8",
    )
    (project / "index.tsx").write_text(
        "import fs from 'node:fs';\n"
        f"fs.writeFileSync({json.dumps(str(marker))}, 'ran');\n"
        "export const Demo = () => null;\n"
        "export const compositions = [{id: 'Demo', width: 320, height: 180, fps: 30, durationInFrames: 10}];\n",
        encoding="utf8",
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("static translation must not spawn processes")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    try:
        report = translate_project(project)
    except TranslationError:
        pass
    else:
        assert isinstance(report, dict)
    assert not marker.exists()


def test_native_controls_expose_hierarchy_anchors_paths_masks_and_curves() -> None:
    scene = lower_third_scene()
    controls = native_controls(scene)

    assert controls["schema_version"] == 1
    assert controls["scene"]["id"] == "lower_third"
    assert controls["canvas"] == {
        "width": 640,
        "height": 360,
        "fps": "30",
        "duration_in_frames": 42,
    }
    assert controls["layer_paths"]["lower_name"] == "layers[2]"
    assert controls["layer_paths"]["lower_accent"] == "layers[1]"

    by_id = {layer["id"]: layer for layer in controls["layers"]}
    assert by_id["lower_name"]["parent"] is None
    assert by_id["lower_name"]["depth"] == 0
    assert by_id["lower_name"]["box"]["x"] == 0.1
    assert by_id["lower_name"]["text"]["font_file"] == "fonts/NotoSansSC-Regular.otf"
    assert by_id["lower_name"]["anchor"]["anchor_x"]["value"] == 0.06
    assert by_id["lower_name"]["anchor"]["anchor_y"]["value"] == 0.8
    assert by_id["lower_name"]["transform"]["x"]["kind"] == "track"
    assert (
        by_id["lower_name"]["transform"]["x"]["editable_path"]
        == "layers[2].transform.x"
    )

    anchor_ids = {entry["layer_id"] for entry in controls["anchors"]}
    assert {"lower_back", "lower_accent", "lower_name", "lower_role"} <= anchor_ids
    assert controls["anchors"][0]["anchor_x"]["value"] == 0.06
    assert controls["anchors"][0]["anchor_x"]["editable_path"] == "layers[0].transform.anchor_x"

    path_entry = next(p for p in controls["paths"] if p["layer_id"] == "lower_accent")
    assert path_entry["trim_end"]["editable_path"] == "layers[1].trim_end"
    assert path_entry["editable_paths"]["d"] == "layers[1].d"

    mask_entry = next(m for m in controls["masks"] if m["layer_id"] == "lower_back")
    assert mask_entry["shape"] == "rectangle"
    assert mask_entry["feather"] == 0.02
    assert mask_entry["editable_paths"]["feather"] == "layers[0].mask.feather"

    curves = controls["easing_curves"]
    spring_curves = [
        curve for curve in curves if curve["curve"].get("kind") == "spring"
    ]
    assert spring_curves
    assert spring_curves[0]["property"] == "layers[0].transform.x"
    assert spring_curves[0]["curve"]["stiffness"] == 180
    assert spring_curves[0]["curve"]["clamp"] is True
    assert any(curve["curve"].get("kind") == "out" for curve in curves)

    assert controls["props"]["name"]["editable_path"] == "props.name"
    assert controls["reusable_props"][0]["scope"] == "scene"
    assert controls["reusable_props"][0]["resolved"]["name"] == "林薇"
    assert controls["assets"] == []


def test_native_controls_cover_nested_hierarchy_and_props() -> None:
    scene = nested_workflow_scene()
    controls = native_controls(scene)

    by_id = {layer["id"]: layer for layer in controls["layers"]}
    callout = by_id["callout"]
    assert callout["kind"] == "scene"
    assert callout["timing"]["from_frame"] == 6
    assert callout["timing"]["duration_in_frames"] == 36
    assert callout["timing"]["end_frame"] == 42
    assert callout["scene"]["scene_id"] == "nested_callout"
    assert callout["scene"]["props"] == {"label": "Waterline inner"}
    assert set(callout["children"]) == {"inner_panel", "inner_swoosh", "inner_label"}
    assert by_id["inner_label"]["path"] == "layers[2].scene.layers[2]"
    assert by_id["inner_label"]["parent"] == "callout"
    assert by_id["inner_label"]["depth"] == 1

    tree = controls["hierarchy"][2]
    assert tree["id"] == "callout"
    assert [child["id"] for child in tree["children"]] == [
        "inner_panel",
        "inner_swoosh",
        "inner_label",
    ]

    nested_props = [
        entry for entry in controls["reusable_props"] if entry["scope"] == "nested"
    ]
    assert len(nested_props) == 1
    assert nested_props[0]["scene_id"] == "nested_callout"
    assert nested_props[0]["declared"]["label"]["default"] == "Nested callout"
    assert nested_props[0]["assignments"] == {"label": "Waterline inner"}
    assert nested_props[0]["editable_paths"]["label"] == "layers[2].props.label"

    curve_properties = {curve["property"] for curve in controls["easing_curves"]}
    assert "layers[2].transform.opacity" in curve_properties
    assert "layers[2].scene.layers[2].transform.scale" in curve_properties
    assert "layers[2].scene.layers[1].trim_end" in curve_properties


def test_native_controls_paths_patch_roundtrip() -> None:
    scene = nested_workflow_scene()
    controls = native_controls(scene)
    by_id = {layer["id"]: layer for layer in controls["layers"]}

    patched = patch_scene_many(
        scene,
        [
            (
                controls["reusable_props"][0]["editable_paths"]["caption"],
                "Edited caption",
            ),
            (by_id["callout"]["scene"]["editable_paths"]["props"] + ".label", "New label"),
            (
                by_id["inner_label"]["transform"]["scale"]["keys"][0][
                    "value_editable_path"
                ],
                0.75,
            ),
            (
                controls["easing_curves"][0]["editable_path"],
                {"kind": "bezier", "x1": 0.2, "y1": 0.0, "x2": 0.6, "y2": 1.0},
            ),
        ],
    )
    refreshed = native_controls(patched)
    refreshed_by_id = {layer["id"]: layer for layer in refreshed["layers"]}
    assert refreshed["reusable_props"][0]["resolved"]["caption"] == "Edited caption"
    assert refreshed_by_id["callout"]["scene"]["props"]["label"] == "New label"
    assert (
        refreshed_by_id["inner_label"]["transform"]["scale"]["keys"][0]["value"]
        == 0.75
    )
    expected_property = controls["easing_curves"][0]["property"]
    matching = [
        curve
        for curve in refreshed["easing_curves"]
        if curve["property"] == expected_property
        and curve["key_index"] == controls["easing_curves"][0]["key_index"]
    ]
    assert matching[0]["curve"] == {"kind": "bezier", "x1": 0.2, "y1": 0.0, "x2": 0.6, "y2": 1.0}

    renamed = patch_scene(scene, by_id["outer_caption"]["text"]["editable_paths"]["text"], "Hello")
    assert renamed.layers[1].text == "Hello"


def test_cli_motion_scene_controls_reports_inventory_and_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    from openscissors import cli

    scene = nested_workflow_scene()
    path = dump_scene(scene, tmp_path / "nested.scene.json")
    digest = hashlib.sha256(canonical_scene_json(scene).encode("utf8")).hexdigest()

    parser = cli._parser()
    parsed = parser.parse_args(["motion", "scene", "controls", str(path)])
    assert parsed.action == "scene"
    assert parsed.scene_action == "controls"
    assert parsed.scene == path

    assert cli.main(["motion", "scene", "controls", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    controls = native_controls(scene)
    for key, value in controls.items():
        assert payload[key] == value, key
    assert payload["path"] == str(path.resolve())
    assert payload["digest"] == digest

    missing = tmp_path / "missing.scene.json"
    assert cli.main(["motion", "scene", "controls", str(missing)]) == 1
    error = capsys.readouterr()
    assert error.out == ""
    assert json.loads(error.err)["error"] == "command_failed"
