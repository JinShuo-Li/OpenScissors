"""Declarative bundled and project-local brand style packs."""

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from .components import flatten_tokens
from .timing import Record

BRAND_DIR = Path(__file__).with_name("brands")


class BrandPack(Record):
    format: Literal["openscissors.brand/1"] = "openscissors.brand/1"
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    version: str = Field(default="1.0.0", pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    name: str
    description: str = ""
    tokens: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_tokens(self):
        if not self.tokens:
            raise ValueError("Brand pack must define tokens")
        for group in ("brand", "color", "type", "safe", "layout", "audio"):
            if group not in self.tokens:
                raise ValueError(f"Brand pack tokens must include a {group!r} section")
        return self


def _directories(root: Path | str | None) -> list[Path]:
    result = [BRAND_DIR]
    if root is not None:
        result.append(Path(root) / ".osc" / "brands")
    return result


def _load_file(path: Path) -> BrandPack:
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid brand pack JSON {path.name}: {exc}") from exc
    pack = BrandPack.model_validate(data)
    if pack.id != path.stem:
        raise ValueError(
            f"Brand pack id {pack.id!r} must match its file name {path.stem!r}"
        )
    return pack


def _find(name: str, root: Path | str | None) -> Path:
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", name or ""):
        raise ValueError(f"Invalid brand pack name: {name}")
    for directory in _directories(root):
        candidate = (directory / f"{name}.json").resolve()
        if candidate.is_file() and candidate.is_relative_to(directory.resolve()):
            return candidate
    raise ValueError(f"Unknown brand pack: {name}")


def load_brand(name: str, root: Path | str | None = None) -> BrandPack:
    return _load_file(_find(name, root))


def brand_tokens(name: str, root: Path | str | None = None) -> dict[str, Any]:
    pack = load_brand(name, root)
    return flatten_tokens(pack.tokens)


def list_brands(root: Path | str | None = None) -> list[dict[str, Any]]:
    found: dict[str, BrandPack] = {}
    for directory in _directories(root):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            pack = _load_file(path)
            found[pack.id] = pack
    return [
        {
            "format": pack.format,
            "id": pack.id,
            "version": pack.version,
            "name": pack.name,
            "description": pack.description,
            "token_count": len(flatten_tokens(pack.tokens)),
        }
        for _, pack in sorted(found.items())
    ]


def describe_brand(name: str, root: Path | str | None = None) -> dict[str, Any]:
    pack = load_brand(name, root)
    flat = flatten_tokens(pack.tokens)
    return {
        **pack.model_dump(mode="json"),
        "flat_tokens": flat,
        "token_count": len(flat),
    }
