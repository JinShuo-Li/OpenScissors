"""Constants, Pydantic records, and document path helpers for typography."""

from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import Field, JsonValue, model_validator

from ..colors import Color
from ..moments import (
    parse_reset,
)
from ..timing import Record

ENGINE = "builtin-svg/1"


FONT_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc"}


SVG_SUPPORTED_TAGS = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon"}


SVG_METADATA_TAGS = {"title", "desc", "metadata"}


SVG_PAINT_ELEMENTS = {"linearGradient", "radialGradient", "pattern"}


SVG_EFFECT_ELEMENTS = {
    "filter",
    "mask",
    "clipPath",
    "marker",
    "symbol",
    "use",
    "image",
    "text",
    "tspan",
    "textPath",
    "style",
    "foreignObject",
    "script",
    "switch",
    "animate",
    "animateTransform",
    "animateMotion",
    "set",
}


OWNED_STYLE_FIELDS = (
    "font",
    "size",
    "color",
    "font_file",
    "font_index",
    "bold",
    "outline",
    "outline_color",
    "shadow",
    "shadow_color",
    "alignment",
)


class TitleStyle(Record):
    """A reusable, resolution-independent title style."""

    name: str = Field(default="Default", pattern="^[a-zA-Z0-9_-]+$")
    font: str = Field(default="DejaVu Sans", min_length=1, pattern=r"^[^,\r\n]+$")
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    size: float = Field(default=0.08, gt=0, le=1)
    color: Color = "#FFFFFF"
    weight: Literal["regular", "bold"] = "regular"
    align: Literal["left", "center", "right"] = "center"
    leading: float = Field(default=1.2, ge=0.5, le=3)
    outline: float = Field(default=0.0, ge=0, le=0.2)
    outline_color: Color = "#000000"
    shadow: float = Field(default=0.0, ge=0, le=0.2)
    shadow_color: Color = "#00000080"


class TypographyRequest(Record):
    action: Literal["restyle", "replace_text", "replace_art", "move"]
    sequence: str = "main"
    target: dict[str, JsonValue] = Field(default_factory=dict)
    style: TitleStyle | None = None
    style_ref: str | None = None
    text: str | None = None
    line: int | None = Field(default=None, ge=0)
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    svg: str | None = None
    svg_markup: str | None = None
    asset_id: str | None = None
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    scale: float = Field(default=1.0, gt=0, le=8)
    fallback_fonts: tuple[str, ...] = ()
    require_coverage: bool = False
    scope: Literal["clip", "asset"] = "clip"
    all: bool = False
    x: float | None = Field(default=None, ge=0, le=1)
    y: float | None = Field(default=None, ge=0, le=1)
    dx: float = 0.0
    dy: float = 0.0
    label: str = ""
    instance: str | None = None

    @model_validator(mode="after")
    def check_request(self):
        if self.action == "restyle" and (self.style is None) == (self.style_ref is None):
            raise ValueError("restyle requires exactly one of style or style_ref")
        if self.action == "replace_text" and self.text is None:
            raise ValueError("replace_text requires text")
        if self.action == "replace_art" and (self.svg is None) == (self.svg_markup is None):
            raise ValueError("replace_art requires exactly one of svg or svg_markup")
        if self.action == "move" and self.x is None and self.y is None and not (
            self.dx or self.dy
        ):
            raise ValueError("move requires x, y, dx or dy")
        return self


def _resolve_list_index(items: list, selector: str) -> int | None:
    if isinstance(selector, str) and selector.startswith("@"):
        try:
            index = int(selector[1:])
        except ValueError:
            return None
        return index if 0 <= index < len(items) else None
    for index, item in enumerate(items):
        if isinstance(item, dict):
            identity = item.get("id")
            if identity is None:
                identity = item.get("name")
            if identity is not None and str(identity) == selector:
                return index
    if isinstance(selector, str) and selector.isdigit():
        index = int(selector)
        return index if 0 <= index < len(items) else None
    return None


def _tokens(path: str) -> list[str]:
    return [part for part in path.strip("/").split("/") if part]


def _doc_get(doc: dict, path: str) -> tuple[bool, Any]:
    tokens = _tokens(path)
    node: Any = doc
    pos = 0
    while pos < len(tokens):
        token = tokens[pos]
        if not isinstance(node, dict) or token not in node:
            return False, None
        node = node[token]
        pos += 1
        if isinstance(node, list):
            if pos >= len(tokens):
                return True, copy.deepcopy(node)
            selector = tokens[pos]
            pos += 1
            index = _resolve_list_index(node, selector)
            if index is None:
                return False, None
            node = node[index]
    return True, copy.deepcopy(node)


def _doc_set_node(node: Any, tokens: list[str], pos: int, value: Any, path: str) -> None:
    if pos >= len(tokens):
        raise ValueError(f"Cannot set {path}")
    token = tokens[pos]
    if not isinstance(node, dict):
        raise ValueError(f"Cannot set {path}: expected an object at {token}")
    if token not in node:
        raise ValueError(f"Cannot set {path}: missing field {token}")
    if pos == len(tokens) - 1:
        node[token] = copy.deepcopy(value)
        return
    child = node[token]
    if isinstance(child, list):
        selector = tokens[pos + 1]
        index = _resolve_list_index(child, selector)
        if index is None:
            if pos + 1 == len(tokens) - 1:
                if not isinstance(value, dict):
                    raise ValueError(f"Cannot create list item for {path}")
                child.append(copy.deepcopy(value))
                return
            raise ValueError(f"Cannot set {path}: missing list item {selector}")
        if pos + 1 == len(tokens) - 1:
            child[index] = copy.deepcopy(value)
            return
        _doc_set_node(child[index], tokens, pos + 2, value, path)
    elif isinstance(child, dict):
        _doc_set_node(child, tokens, pos + 1, value, path)
    else:
        raise ValueError(f"Cannot set {path}: {token} is not a container")


def _doc_set(doc: dict, path: str, value: Any) -> None:
    _doc_set_node(doc, _tokens(path), 0, value, path)


def _doc_delete(doc: dict, path: str) -> bool:
    tokens = _tokens(path)
    node: Any = doc
    pos = 0
    while pos < len(tokens):
        token = tokens[pos]
        if not isinstance(node, dict) or token not in node:
            return False
        child = node[token]
        if pos == len(tokens) - 1:
            del node[token]
            return True
        if isinstance(child, list):
            selector = tokens[pos + 1]
            index = _resolve_list_index(child, selector)
            if index is None:
                return False
            if pos + 1 == len(tokens) - 1:
                del child[index]
                return True
            node = child[index]
            pos += 2
        else:
            node = child
            pos += 1
    return False


def _expand_type_reset(reset: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    expanded: list[str] = []
    for pattern in parse_reset(reset):
        expanded.extend(
            [
                pattern,
                f"*/{pattern}",
                f"*/{pattern}/*",
                f"{pattern}/*",
            ]
        )
    return tuple(dict.fromkeys(expanded))

