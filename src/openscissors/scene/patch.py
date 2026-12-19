"""Path-addressed inspection and validated patching of scene documents."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from .schema import Scene, canonical_scene_json, dump_scene, load_scene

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
