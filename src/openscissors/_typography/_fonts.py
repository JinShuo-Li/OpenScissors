"""Font discovery, glyph coverage, and deterministic font selection."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any

from fontTools.ttLib import TTFont, TTLibError
from PIL import ImageFont

from ..moments import (
    atomic_write_bytes,
)
from ._models import FONT_SUFFIXES


def _default_font_path() -> Path | None:
    candidates = [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/Library/Fonts/DejaVuSans.ttf"),
        Path("C:/Windows/Fonts/DejaVuSans.ttf"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 12)
        path = getattr(font, "path", None)
        if path and Path(path).is_file():
            return Path(path)
    except OSError:
        pass
    return None


def _display_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


def _inspect_font(path: Path | str, root: Path, font_index: int = 0) -> dict[str, Any]:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path(root) / candidate
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise ValueError(f"Font file not found: {path}")
    if candidate.suffix.lower() not in FONT_SUFFIXES:
        raise ValueError("Font must be a TrueType or OpenType font or collection")
    try:
        with TTFont(candidate, fontNumber=font_index, lazy=True) as face:
            cmap = face.getBestCmap() or {}
            try:
                family = face["name"].getBestFamilyName()
            except (KeyError, AttributeError):
                family = candidate.stem
            glyph_order = face.getGlyphOrder()
    except (TTLibError, OSError, KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"Invalid font or face index for {candidate}") from exc
    return {
        "path": _display_path(root, candidate),
        "absolute_path": str(candidate),
        "family": family or candidate.stem,
        "index": font_index,
        "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        "glyph_count": len(glyph_order),
        "_cmap": set(cmap.keys()),
    }


def _entry(codepoint: int) -> dict[str, str]:
    char = chr(codepoint)
    return {
        "char": char if char.isprintable() else f"\\u{codepoint:04x}",
        "codepoint": f"U+{codepoint:04X}",
    }


def glyph_coverage(
    text: str,
    font_file: str | None = None,
    *,
    root: Path | str = ".",
    font_index: int = 0,
    fallbacks: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Inspect actual font cmap coverage for the characters in text."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    root_path = Path(root)
    if font_file is None:
        default = _default_font_path()
        if default is None:
            return {
                "kind": "glyph_coverage",
                "text": text,
                "verified": False,
                "ok": None,
                "coverage": None,
                "required": [],
                "missing": [],
                "remaining_missing": [],
                "fallbacks": [],
                "reason": "No inspectable font was found on this host",
                "provenance": {"engine": "fontTools", "method": "cmap"},
            }
        primary = _inspect_font(default, root_path, font_index)
        requested_primary = None
    else:
        primary = _inspect_font(font_file, root_path, font_index)
        requested_primary = font_file
    codepoints: list[int] = []
    seen = set()
    for char in text:
        if char.isspace():
            continue
        value = ord(char)
        if value not in seen:
            seen.add(value)
            codepoints.append(value)
    primary_cmap = primary.pop("_cmap")
    required = [_entry(value) for value in codepoints]
    missing_codes = [value for value in codepoints if value not in primary_cmap]
    covered = len(codepoints) - len(missing_codes)
    remaining = list(missing_codes)
    fallback_rows = []
    chain_used: list[str] = []
    for fallback in fallbacks:
        fallback_font = _inspect_font(fallback, root_path, font_index=0)
        fallback_cmap = fallback_font.pop("_cmap")
        covers = [value for value in remaining if value in fallback_cmap]
        remaining = [value for value in remaining if value not in fallback_cmap]
        alone_ok = all(value in fallback_cmap for value in codepoints)
        if covers:
            chain_used.append(fallback_font["path"])
        fallback_rows.append(
            {
                "font": fallback_font,
                "requested": str(fallback),
                "covers": [_entry(value) for value in covers],
                "alone_ok": alone_ok,
                "remaining": len(remaining),
            }
        )
    verified = True
    total = len(codepoints)
    return {
        "kind": "glyph_coverage",
        "text": text,
        "verified": verified,
        "font": {**primary, "requested": requested_primary},
        "required": required,
        "missing": [_entry(value) for value in missing_codes],
        "coverage": round((total - len(remaining)) / total, 4) if total else 1.0,
        "primary_coverage": round(covered / total, 4) if total else 1.0,
        "ok": not remaining,
        "remaining_missing": [_entry(value) for value in remaining],
        "fallbacks": fallback_rows,
        "fallback_chain_used": chain_used,
        "provenance": {"engine": "fontTools", "method": "cmap"},
    }


def _font_project_source(root: Path, value: str) -> tuple[Path, str, bool, str | None]:
    """Return (inspect_path, project_relative_path, copy_needed, imported_from)."""
    base = Path(root).resolve()
    candidate = Path(value)
    if candidate.is_absolute():
        source = candidate.resolve()
        if not source.is_file():
            raise ValueError(f"Font file not found: {value}")
        if source.suffix.lower() not in FONT_SUFFIXES:
            raise ValueError("Font must be a TrueType or OpenType font or collection")
        if source.is_relative_to(base):
            return source, source.relative_to(base).as_posix(), False, None
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
        rel = f"typography-media/fonts/{digest}{source.suffix.lower()}"
        return source, rel, True, str(value)
    if ".." in candidate.parts:
        raise ValueError(f"Font path must stay inside the project root: {value}")
    source = (base / candidate).resolve()
    if not source.is_relative_to(base):
        raise ValueError(f"Font path must stay inside the project root: {value}")
    if not source.is_file():
        raise ValueError(f"Font file not found: {value}")
    if source.suffix.lower() not in FONT_SUFFIXES:
        raise ValueError("Font must be a TrueType or OpenType font or collection")
    return source, source.relative_to(base).as_posix(), False, None


def _materialize_font_copy(root: Path, source: Path, rel: str, materialize: bool) -> None:
    if not materialize:
        return
    destination = Path(root) / rel
    if destination.is_file():
        return
    atomic_write_bytes(destination, source.read_bytes())


def _with_display_path(
    coverage: dict[str, Any], rel: str | None, imported_from: str | None
) -> dict[str, Any]:
    result = copy.deepcopy(coverage)
    if result.get("verified") and rel is not None:
        result["font"]["path"] = rel
        if imported_from is not None:
            result["font"]["source_path"] = imported_from
    return result


def choose_font_for_text(
    root: Path | str,
    text: str,
    primary_font_file: str | None,
    *,
    font_index: int = 0,
    fallback_fonts: tuple[str, ...] | list[str] = (),
    materialize: bool = False,
) -> dict[str, Any]:
    """Inspect coverage and choose one renderable font (with fallback if needed)."""
    root_path = Path(root)
    warnings: list[str] = []
    fallback_used = False
    imported_from = None

    def inspect_fallback(fallback: str):
        nonlocal fallback_used, imported_from
        fsource, frel, fcopy, forigin = _font_project_source(root_path, fallback)
        alone = glyph_coverage(text, str(fsource), root=root_path, font_index=0)
        if alone.get("ok") is True:
            _materialize_font_copy(root_path, fsource, frel, materialize)
            fallback_used = True
            imported_from = forigin
            coverage = _with_display_path(alone, frel, forigin)
            return frel, coverage
        return None, None

    if primary_font_file is None:
        coverage = glyph_coverage(
            text, None, root=root_path, font_index=font_index, fallbacks=tuple(fallback_fonts)
        )
        if coverage.get("verified") is False:
            warnings.append("No inspectable default font was found for glyph coverage")
        if coverage.get("ok") is False:
            for fallback in fallback_fonts:
                chosen, alone = inspect_fallback(fallback)
                if chosen is not None:
                    alone["primary_missing"] = coverage["missing"]
                    alone["primary_font"] = coverage["font"]
                    return {
                        "font_file": chosen,
                        "font_index": font_index,
                        "coverage": alone,
                        "fallback_used": True,
                        "imported_from": imported_from,
                        "ok": True,
                        "warnings": warnings,
                    }
                try:
                    _font_project_source(root_path, fallback)
                except ValueError as exc:
                    warnings.append(str(exc))
            coverage["single_font"] = False
            coverage["ok"] = False
        return {
            "font_file": None,
            "font_index": font_index,
            "coverage": coverage,
            "fallback_used": False,
            "imported_from": None,
            "ok": coverage.get("ok") is True,
            "warnings": warnings,
        }

    source, rel, copy_needed, origin = _font_project_source(root_path, primary_font_file)
    primary = glyph_coverage(text, str(source), root=root_path, font_index=font_index)
    coverage = _with_display_path(primary, rel, origin)
    if primary.get("ok") is True:
        _materialize_font_copy(root_path, source, rel, materialize)
        return {
            "font_file": rel,
            "font_index": font_index,
            "coverage": coverage,
            "fallback_used": False,
            "imported_from": origin,
            "ok": True,
            "warnings": warnings,
        }
    for fallback in fallback_fonts:
        chosen, alone = inspect_fallback(fallback)
        if chosen is not None:
            alone["primary_missing"] = coverage["missing"]
            alone["primary_font"] = coverage["font"]
            _materialize_font_copy(root_path, source, rel, materialize)
            return {
                "font_file": chosen,
                "font_index": 0 if fallback_used else font_index,
                "coverage": alone,
                "fallback_used": True,
                "imported_from": imported_from,
                "ok": True,
                "warnings": warnings,
            }
        try:
            _font_project_source(root_path, fallback)
        except ValueError as exc:
            warnings.append(str(exc))
    chain = glyph_coverage(
        text, str(source), root=root_path, font_index=font_index, fallbacks=tuple(fallback_fonts)
    )
    chain = _with_display_path(chain, rel, origin)
    if chain.get("remaining_missing"):
        warnings.append(
            "Font lacks glyphs: "
            + ", ".join(item["codepoint"] for item in chain["remaining_missing"])
        )
    chain["single_font"] = False
    chain["ok"] = False
    _materialize_font_copy(root_path, source, rel, materialize)
    return {
        "font_file": rel,
        "font_index": font_index,
        "coverage": chain,
        "fallback_used": False,
        "imported_from": origin,
        "ok": False,
        "warnings": warnings,
    }


def _font_reference(
    root: Path, value: str | None, info: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        source, rel, copy_needed, origin = _font_project_source(root, value)
    except ValueError:
        if info is not None and info.get("path") == value and info.get("sha256"):
            return {
                "path": value,
                "sha256": info["sha256"],
                "copy_needed": bool(info.get("source_path")),
                "imported_from": info.get("source_path"),
                "materialized": False,
            }
        raise
    return {
        "path": rel,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "copy_needed": copy_needed,
        "imported_from": origin,
    }

