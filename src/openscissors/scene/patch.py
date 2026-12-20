"""Path-addressed inspection and validated patching of scene documents."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from .schema import Scene, canonical_scene_json, dump_scene, load_scene, resolve_props

_TOKEN = re.compile(r"([^.[\]]+)|\[(\d+)\]")


class ScenePatchError(ValueError):
    """A scene patch path or value is invalid; the original scene is untouched."""


def parse_path(path: str) -> list[str | int]:
    if not path:
        raise ScenePatchError("Patch path cannot be empty")
    tokens: list[str | int] = []
    position = 0
    length = len(path)
    while position < length:
        if path[position] == ".":
            position += 1
            if position == length or path[position] == ".":
                raise ScenePatchError(f"Invalid scene path syntax near: {path[position:]}")
            continue
        match = _TOKEN.match(path, position)
        if match is None:
            raise ScenePatchError(f"Invalid scene path syntax near: {path[position:]}")
        name, index = match.groups()
        tokens.append(int(index) if index is not None else name)
        position = match.end()
    if not tokens:
        raise ScenePatchError(f"Invalid scene path: {path}")
    return tokens


def _traverse(node: Any, tokens: list[str | int]) -> Any:
    current = node
    for token in tokens:
        if isinstance(token, int):
            if not isinstance(current, list) or token < 0 or token >= len(current):
                raise ScenePatchError(f"Index {token} is out of range")
            current = current[token]
        else:
            if not isinstance(current, dict) or token not in current:
                raise ScenePatchError(f"Unknown field: {token}")
            current = current[token]
    return current


def get_scene_value(scene: Scene, path: str) -> Any:
    """Read a JSON value from a scene using a dotted/indexed path."""
    document = json.loads(canonical_scene_json(scene))
    return _traverse(document, parse_path(path))


def _walk_layer_paths(
    layers: list[dict[str, Any]], prefix: str
) -> list[tuple[str, dict[str, Any]]]:
    result: list[tuple[str, dict[str, Any]]] = []
    for index, layer in enumerate(layers):
        path = f"{prefix}[{index}]"
        result.append((path, layer))
        kind = layer.get("kind")
        if kind in ("group", "sequence", "loop", "freeze", "time_remap"):
            result.extend(_walk_layer_paths(layer.get("children", []), f"{path}.children"))
        elif kind == "series":
            for item_index, item in enumerate(layer.get("items", [])):
                result.extend(
                    _walk_layer_paths(
                        [item["layer"]], f"{path}.items[{item_index}]"
                    )
                )
        elif kind == "transition_series":
            for item_index, item in enumerate(layer.get("items", [])):
                result.extend(
                    _walk_layer_paths(
                        [item["layer"]], f"{path}.items[{item_index}]"
                    )
                )
        elif kind == "scene":
            result.extend(
                _walk_layer_paths(
                    layer.get("scene", {}).get("layers", []),
                    f"{path}.scene.layers",
                )
            )
    return result


def layer_paths(scene: Scene) -> dict[str, str]:
    """Map scene layer IDs to JSON paths, including nested containers."""
    document = json.loads(canonical_scene_json(scene))
    mapping: dict[str, str] = {}
    for path, layer in _walk_layer_paths(document.get("layers", []), "layers"):
        layer_id = layer.get("id")
        if isinstance(layer_id, str):
            mapping[layer_id] = path
    return mapping


def inspect_scene(scene: Scene, path: str | None = None) -> Any:
    """Inspect a whole scene or one path-addressed property."""
    if path is None:
        return json.loads(canonical_scene_json(scene))
    return get_scene_value(scene, path)


def _set_document_value(document: Any, tokens: list[str | int], value: Any) -> None:
    if not tokens:
        raise ScenePatchError("Cannot replace the root scene document")
    parent = _traverse(document, tokens[:-1])
    last = tokens[-1]
    if isinstance(last, int):
        if not isinstance(parent, list) or last < 0 or last >= len(parent):
            raise ScenePatchError(f"Index {last} is out of range")
        parent[last] = value
    else:
        if not isinstance(parent, dict) or last not in parent:
            raise ScenePatchError(f"Unknown field: {last}")
        parent[last] = value


def patch_scene(scene: Scene, path: str, value: Any) -> Scene:
    """Return a validated scene with one JSON property replaced atomically."""
    return patch_scene_many(scene, [(path, value)])


def patch_scene_many(
    scene: Scene, patches: dict[str, Any] | list[tuple[str, Any]]
) -> Scene:
    """Apply several path-addressed patches and validate once at the boundary."""
    items = list(patches.items()) if isinstance(patches, dict) else list(patches)
    document = json.loads(canonical_scene_json(scene))
    for path, value in items:
        tokens = parse_path(path)
        _set_document_value(document, tokens, copy.deepcopy(value))
    try:
        return Scene.model_validate(document)
    except Exception as exc:
        raise ScenePatchError(f"Patched scene is invalid: {exc}") from exc


def patch_scene_file(
    source: Path | str,
    patches: dict[str, Any] | list[tuple[str, Any]],
    output: Path | str | None = None,
) -> tuple[Scene, Path]:
    """Validate a patch against a scene file and optionally write the new record."""
    path = Path(source)
    scene = load_scene(path)
    patched = patch_scene_many(scene, patches)
    destination = Path(output) if output is not None else path
    dump_scene(patched, destination)
    return patched, destination


def _channel_summary(value: Any, path: str) -> dict[str, Any]:
    if isinstance(value, dict) and value.get("kind") == "track":
        return {
            "kind": "track",
            "editable_path": path,
            "extrapolate": value.get("extrapolate", "clamp"),
            "keys": [
                {
                    "at": key.get("at"),
                    "value": key.get("value"),
                    "ease": key.get("ease"),
                    "editable_path": f"{path}.keys[{index}]",
                    "value_editable_path": f"{path}.keys[{index}].value",
                    "ease_editable_path": f"{path}.keys[{index}].ease",
                }
                for index, key in enumerate(value.get("keys", []))
            ],
        }
    if isinstance(value, dict) and value.get("kind") in ("noise", "random"):
        return {
            "kind": value["kind"],
            "editable_path": path,
            "parameters": {
                key: value[key] for key in sorted(value) if key != "kind"
            },
        }
    return {"kind": "static", "editable_path": path, "value": value}


def _ease_curve(ease: Any) -> dict[str, Any]:
    if isinstance(ease, str):
        return {"kind": ease}
    if isinstance(ease, dict):
        return {key: ease[key] for key in sorted(ease)}
    return {"kind": "unknown"}


def _track_curves(
    value: Any,
    property_path: str,
    *,
    layer_id: str,
    curves: list[dict[str, Any]],
) -> None:
    if not isinstance(value, dict):
        return
    kind = value.get("kind")
    if kind in ("track", "color_track"):
        keys = value.get("keys", [])
        for index, key in enumerate(keys):
            ease = key.get("ease", "linear")
            if ease != "linear":
                curves.append(
                    {
                        "layer_id": layer_id,
                        "property": property_path,
                        "key_index": index,
                        "at": key.get("at"),
                        "value": key.get("value"),
                        "curve": _ease_curve(ease),
                        "editable_path": f"{property_path}.keys[{index}].ease",
                    }
                )


def _tree_node(record: dict[str, Any], children: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "kind": record["kind"],
        "path": record["path"],
        "children": children,
    }


def native_controls(scene: Scene) -> dict[str, Any]:
    """Structured native control inventory for the review desk and agents.

    Every control reports the JSON path accepted by :func:`patch_scene`, so a
    viewer can bind sliders, keyframe editors, path editors and mask handles to
    ordinary scene records without a separate control document. Easing curves
    include transform, colour, path trim and mask channels plus series
    transitions; reusable props cover the root scene and each nested scene.
    """
    document = json.loads(canonical_scene_json(scene))
    layers: list[dict[str, Any]] = []
    anchors: list[dict[str, Any]] = []
    paths: list[dict[str, Any]] = []
    masks: list[dict[str, Any]] = []
    curves: list[dict[str, Any]] = []
    reusable_props: list[dict[str, Any]] = []
    counter = {"value": 0}

    def channel_curves(record: dict[str, Any], layer: dict[str, Any]) -> None:
        layer_id = record["id"]
        layer_path = record["path"]
        transform = layer.get("transform") or {}
        for name in (
            "x",
            "y",
            "scale",
            "rotation",
            "opacity",
            "anchor_x",
            "anchor_y",
        ):
            if name in transform:
                _track_curves(
                    transform[name],
                    f"{layer_path}.transform.{name}",
                    layer_id=layer_id,
                    curves=curves,
                )

    def describe(
        layer: dict[str, Any],
        layer_path: str,
        parent: str | None,
        depth: int,
        index: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        layer_id = layer.get("id", "")
        counter["value"] += 1
        kind = layer.get("kind", "")
        record: dict[str, Any] = {
            "id": layer_id,
            "kind": kind,
            "path": layer_path,
            "parent": parent,
            "depth": depth,
            "index": index,
            "order": counter["value"],
            "enabled": layer.get("enabled", True),
            "timing": {
                "from_frame": layer.get("from_frame", 0),
                "duration_in_frames": layer.get("duration_in_frames"),
                "trim_start": layer.get("trim_start", 0),
                "end_frame": (
                    layer.get("from_frame", 0) + layer["duration_in_frames"]
                    if layer.get("duration_in_frames") is not None
                    else None
                ),
            },
            "children": [],
            "editable_paths": {
                "enabled": f"{layer_path}.enabled",
                "from_frame": f"{layer_path}.from_frame",
                "duration_in_frames": f"{layer_path}.duration_in_frames",
                "trim_start": f"{layer_path}.trim_start",
            },
        }
        if "transform" in layer:
            transform = layer["transform"]
            summary = {
                name: _channel_summary(transform.get(name), f"{layer_path}.transform.{name}")
                for name in (
                    "x",
                    "y",
                    "scale",
                    "rotation",
                    "opacity",
                    "anchor_x",
                    "anchor_y",
                )
            }
            record["transform"] = summary
            record["anchor"] = {
                "anchor_x": summary["anchor_x"],
                "anchor_y": summary["anchor_y"],
                "editable_paths": {
                    "anchor_x": f"{layer_path}.transform.anchor_x",
                    "anchor_y": f"{layer_path}.transform.anchor_y",
                },
            }
            anchors.append(
                {
                    "layer_id": layer_id,
                    "path": layer_path,
                    "anchor_x": summary["anchor_x"],
                    "anchor_y": summary["anchor_y"],
                    "editable_paths": {
                        "anchor_x": f"{layer_path}.transform.anchor_x",
                        "anchor_y": f"{layer_path}.transform.anchor_y",
                    },
                }
            )
        if "box" in layer:
            box = layer["box"]
            record["box"] = {
                "x": box.get("x", 0.0),
                "y": box.get("y", 0.0),
                "width": box.get("width", 1.0),
                "height": box.get("height", 1.0),
                "editable_paths": {
                    name: f"{layer_path}.box.{name}"
                    for name in ("x", "y", "width", "height")
                },
            }
        if "mask" in layer and layer["mask"] is not None:
            mask = layer["mask"]
            mask_summary = {
                "shape": mask.get("shape", "ellipse"),
                "x": _channel_summary(mask.get("x"), f"{layer_path}.mask.x"),
                "y": _channel_summary(mask.get("y"), f"{layer_path}.mask.y"),
                "width": _channel_summary(mask.get("width"), f"{layer_path}.mask.width"),
                "height": _channel_summary(mask.get("height"), f"{layer_path}.mask.height"),
                "feather": mask.get("feather", 0.0),
                "invert": mask.get("invert", False),
                "editable_paths": {
                    name: f"{layer_path}.mask.{name}"
                    for name in ("shape", "x", "y", "width", "height", "feather", "invert")
                },
            }
            record["mask"] = mask_summary
            masks.append({"layer_id": layer_id, "path": layer_path, **mask_summary})
            for name in ("x", "y", "width", "height"):
                _track_curves(
                    mask.get(name),
                    f"{layer_path}.mask.{name}",
                    layer_id=layer_id,
                    curves=curves,
                )
        if kind == "path":
            for name in ("trim_start", "trim_end", "stroke"):
                _track_curves(
                    layer.get(name),
                    f"{layer_path}.{name}",
                    layer_id=layer_id,
                    curves=curves,
                )
            path_summary = {
                "d": layer.get("d", ""),
                "box": record.get("box"),
                "view_box": list(layer.get("view_box", [])),
                "preserve_aspect": layer.get("preserve_aspect", True),
                "fill": layer.get("fill"),
                "stroke": _channel_summary(layer.get("stroke"), f"{layer_path}.stroke"),
                "stroke_width": layer.get("stroke_width"),
                "trim_start": _channel_summary(
                    layer.get("trim_start"), f"{layer_path}.trim_start"
                ),
                "trim_end": _channel_summary(layer.get("trim_end"), f"{layer_path}.trim_end"),
                "linecap": layer.get("linecap", "butt"),
                "linejoin": layer.get("linejoin", "round"),
                "editable_paths": {
                    name: f"{layer_path}.{name}"
                    for name in (
                        "d",
                        "box",
                        "view_box",
                        "preserve_aspect",
                        "fill",
                        "stroke",
                        "stroke_width",
                        "trim_start",
                        "trim_end",
                        "linecap",
                        "linejoin",
                        "transform",
                        "mask",
                    )
                },
            }
            record["path_geometry"] = path_summary
            paths.append({"layer_id": layer_id, "layer_path": layer_path, **path_summary})
        if kind == "text":
            _track_curves(
                layer.get("color"),
                f"{layer_path}.color",
                layer_id=layer_id,
                curves=curves,
            )
            record["text"] = {
                "text": layer.get("text", ""),
                "box": record.get("box"),
                "font_family": layer.get("font_family", "Arial"),
                "font_file": layer.get("font_file"),
                "size": layer.get("size"),
                "weight": layer.get("weight"),
                "color": _channel_summary(layer.get("color"), f"{layer_path}.color"),
                "align": layer.get("align", "left"),
                "valign": layer.get("valign", "top"),
                "editable_paths": {
                    name: f"{layer_path}.{name}"
                    for name in (
                        "text",
                        "box",
                        "font_family",
                        "font_file",
                        "size",
                        "weight",
                        "italic",
                        "line_height",
                        "letter_spacing",
                        "color",
                        "align",
                        "valign",
                        "wrap",
                        "fit",
                        "outline",
                        "shadow",
                        "transform",
                        "mask",
                    )
                },
            }
        if kind in ("image", "animated_image", "video", "audio", "waveform", "spectrum"):
            media_fields = ["asset", "source_start", "volume", "loop", "play_audio"]
            if "box" in layer:
                media_fields.append("box")
            if "transform" in layer:
                media_fields.append("transform")
            if "mask" in layer:
                media_fields.append("mask")
            record["media"] = {
                "asset": layer.get("asset"),
                "fit": layer.get("fit"),
                "source_start": str(layer.get("source_start", "0")),
                "volume": layer.get("volume"),
                "loop": layer.get("loop"),
                "play_audio": layer.get("play_audio"),
                "editable_paths": {
                    name: f"{layer_path}.{name}"
                    for name in media_fields
                    if name in layer or name == "box"
                },
            }
        if kind == "chart":
            _track_curves(
                layer.get("progress"),
                f"{layer_path}.progress",
                layer_id=layer_id,
                curves=curves,
            )
            record["chart"] = {
                "chart": layer.get("chart"),
                "box": record.get("box"),
                "title": layer.get("title"),
                "data_from_prop": layer.get("data_from_prop"),
                "progress": _channel_summary(
                    layer.get("progress"), f"{layer_path}.progress"
                ),
                "editable_paths": {
                    name: f"{layer_path}.{name}"
                    for name in (
                        "chart",
                        "data",
                        "title",
                        "colors",
                        "progress",
                        "box",
                        "transform",
                    )
                },
            }

        child_nodes: list[dict[str, Any]] = []
        children_ids: list[str] = []
        next_prefix = None
        if kind in ("group", "sequence", "loop", "freeze", "time_remap"):
            next_prefix = f"{layer_path}.children"
            child_layers = layer.get("children", [])
        elif kind in ("series", "transition_series"):
            child_layers = []
            for item_index, item in enumerate(layer.get("items", [])):
                item_path = f"{layer_path}.items[{item_index}]"
                item_layer = item.get("layer")
                if isinstance(item_layer, dict):
                    child, nodes = describe(
                        item_layer,
                        f"{item_path}.layer",
                        layer_id,
                        depth + 1,
                        item_index,
                    )
                    child["container_item"] = {
                        "path": item_path,
                        "duration_in_frames": item.get("duration_in_frames"),
                        "transition": item.get("transition"),
                        "editable_path": item_path,
                    }
                    children_ids.append(child["id"])
                    child_nodes.append(_tree_node(child, nodes))
                    layers.append(child)
                transition = item.get("transition")
                if isinstance(transition, dict) and transition.get("ease", "linear") != "linear":
                    curves.append(
                        {
                            "layer_id": layer_id,
                            "property": f"{item_path}.transition",
                            "key_index": item_index,
                            "at": None,
                            "value": transition.get("duration_in_frames"),
                            "curve": _ease_curve(transition.get("ease")),
                            "editable_path": f"{item_path}.transition.ease",
                        }
                    )
            child_layers = []
        elif kind == "scene":
            nested = layer.get("scene", {})
            child_layers = nested.get("layers", [])
            next_prefix = f"{layer_path}.scene.layers"
            nested_props = nested.get("props", {})
            record["scene"] = {
                "scene_id": nested.get("id"),
                "width": nested.get("width"),
                "height": nested.get("height"),
                "fps": nested.get("fps"),
                "duration_in_frames": nested.get("duration_in_frames"),
                "props": layer.get("props", {}),
                "editable_paths": {
                    "props": f"{layer_path}.props",
                    "box": f"{layer_path}.box",
                    "fit": f"{layer_path}.fit",
                    "transform": f"{layer_path}.transform",
                },
                "declared_props": {
                    name: {
                        key: value
                        for key, value in spec.items()
                        if key in ("type", "default", "required", "description", "choices", "minimum", "maximum")
                    }
                    for name, spec in nested_props.items()
                },
            }
            reusable_props.append(
                {
                    "scope": "nested",
                    "layer_id": layer_id,
                    "scene_id": nested.get("id"),
                    "path": f"{layer_path}.props",
                    "declared": record["scene"]["declared_props"],
                    "assignments": layer.get("props", {}),
                    "editable_paths": {
                        name: f"{layer_path}.props.{name}"
                        for name in layer.get("props", {})
                    },
                }
            )
        else:
            child_layers = []

        if next_prefix is not None:
            for child_index, child_layer in enumerate(child_layers):
                if not isinstance(child_layer, dict):
                    continue
                child, nodes = describe(
                    child_layer,
                    f"{next_prefix}[{child_index}]",
                    layer_id,
                    depth + 1,
                    child_index,
                )
                children_ids.append(child["id"])
                child_nodes.append(_tree_node(child, nodes))
                layers.append(child)
        record["children"] = children_ids
        channel_curves(record, layer)
        return record, child_nodes

    top_nodes: list[dict[str, Any]] = []
    for index, layer in enumerate(document.get("layers", [])):
        if not isinstance(layer, dict):
            continue
        record, child_nodes = describe(layer, f"layers[{index}]", None, 0, index)
        top_nodes.append(_tree_node(record, child_nodes))
        layers.append(record)

    props_spec = {
        name: {
            "type": spec.type,
            "default": spec.default,
            "required": spec.required,
            "description": spec.description,
            "choices": list(spec.choices),
            "minimum": spec.minimum,
            "maximum": spec.maximum,
            "editable_path": f"props.{name}",
            "default_editable_path": f"props.{name}.default",
        }
        for name, spec in scene.props.items()
    }
    resolved: dict[str, Any] | None
    resolution_error: str | None = None
    try:
        resolved = resolve_props(scene)
    except ValueError as exc:
        resolved = None
        resolution_error = str(exc)
    reusable_props.insert(
        0,
        {
            "scope": "scene",
            "scene_id": scene.id,
            "path": "props",
            "declared": props_spec,
            "resolved": resolved,
            "resolution_error": resolution_error,
            "editable_paths": {
                name: f"props.{name}.default" for name in scene.props
            },
        },
    )

    return {
        "schema_version": 1,
        "scene": {
            "id": scene.id,
            "title": scene.title,
            "folder": scene.folder,
            "width": scene.width,
            "height": scene.height,
            "fps": str(scene.fps),
            "duration_in_frames": scene.duration_in_frames,
            "background": scene.background,
            "seed": scene.seed,
        },
        "canvas": {
            "width": scene.width,
            "height": scene.height,
            "fps": str(scene.fps),
            "duration_in_frames": scene.duration_in_frames,
        },
        "metadata": scene.metadata.model_dump(mode="json"),
        "layers": layers,
        "hierarchy": top_nodes,
        "layer_paths": layer_paths(scene),
        "anchors": anchors,
        "paths": paths,
        "masks": masks,
        "easing_curves": curves,
        "props": props_spec,
        "reusable_props": reusable_props,
        "assets": [
            {"id": asset.id, "kind": asset.kind, "path": asset.path, "label": asset.label}
            for asset in scene.assets
        ],
    }


def scene_metadata_report(scene: Scene) -> dict[str, Any]:
    """Compact machine-readable scene summary for agents and studio inspectors."""
    return {
        "id": scene.id,
        "title": scene.title,
        "schema_version": scene.schema_version,
        "width": scene.width,
        "height": scene.height,
        "fps": str(scene.fps),
        "duration_in_frames": scene.duration_in_frames,
        "props": {
            name: {
                "type": spec.type,
                "required": spec.required,
                "default": spec.default,
                "description": spec.description,
                "choices": list(spec.choices),
                "minimum": spec.minimum,
                "maximum": spec.maximum,
            }
            for name, spec in scene.props.items()
        },
        "metadata": scene.metadata.model_dump(mode="json"),
        "assets": [
            {"id": asset.id, "kind": asset.kind, "path": asset.path, "label": asset.label}
            for asset in scene.assets
        ],
        "layer_paths": layer_paths(scene),
    }
