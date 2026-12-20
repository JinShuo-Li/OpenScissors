"""Reusable title-style catalog persistence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..moments import (
    atomic_write_bytes,
    editorial_state_path,
)
from ._models import TitleStyle, TypographyRequest


def _load_style_catalog(root: Path | str) -> dict[str, Any]:
    path = editorial_state_path(root, "styles.json")
    if not path.is_file():
        return {"schema_version": 1, "styles": {}}
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid title style catalog {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("styles", {}), dict):
        raise ValueError(f"Invalid title style catalog {path}")
    data.setdefault("schema_version", 1)
    data.setdefault("styles", {})
    return data


def _save_style_catalog(root: Path | str, catalog: dict[str, Any]) -> Path:
    path = editorial_state_path(root, "styles.json")
    payload = json.dumps(catalog, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_bytes(path, payload.encode("utf8"))


def save_title_style(
    root: Path | str, style: TitleStyle | dict[str, Any], *, overwrite: bool = True
) -> dict[str, Any]:
    """Persist a reusable title style in the project-local style catalog."""
    if isinstance(style, TitleStyle):
        validated = style
        defaults_filled = []
    else:
        validated = TitleStyle.model_validate(style)
        defaults_filled = sorted(set(TitleStyle.model_fields) - set(style))
    catalog = _load_style_catalog(root)
    if validated.name in catalog["styles"] and not overwrite:
        raise FileExistsError(f"Title style already exists: {validated.name}")
    data = validated.model_dump(mode="json")
    catalog["styles"][validated.name] = data
    _save_style_catalog(root, catalog)
    return {
        "kind": "title_style",
        "style": data,
        "defaults_filled": defaults_filled,
        "catalog": str(editorial_state_path(root, "styles.json")),
    }


def load_title_styles(root: Path | str) -> dict[str, Any]:
    """List saved reusable title styles."""
    catalog = _load_style_catalog(root)
    validated = {}
    for name, value in sorted(catalog["styles"].items()):
        model = TitleStyle.model_validate(value)
        validated[name] = model.model_dump(mode="json")
    return {"kind": "title_styles", "styles": validated, "count": len(validated)}


def get_title_style(root: Path | str, name: str) -> TitleStyle:
    catalog = _load_style_catalog(root)
    if name not in catalog["styles"]:
        raise ValueError(f"Unknown title style: {name}")
    return TitleStyle.model_validate(catalog["styles"][name])


def _resolve_style(root: Path | str, request: TypographyRequest) -> TitleStyle:
    if request.style_ref is not None:
        return get_title_style(root, request.style_ref)
    if request.style is not None:
        return request.style
    raise ValueError("No title style provided")

