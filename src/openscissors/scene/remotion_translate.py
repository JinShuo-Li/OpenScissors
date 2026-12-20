"""Static TSX subset translation and durable frozen fallback lifecycle.

The translator never executes TSX. Unsupported constructs are reported,
isolated as live subtrees where a temporal boundary makes that separable, or
the enclosing composition falls back to a frozen playback artifact.
"""

from __future__ import annotations

import ast
import copy
import html
import json
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from PIL import Image
from pydantic import Field

from ..media import probe
from ..timing import Rational, Record
from . import builders as B
from .remotion import (
    REMOTION_VERSION,
    RemotionError,
    _reject_json_constant,
    _safe_entry,
    project_fingerprint,
)
from .schema import (
    Box,
    PropSpec,
    canonical_scene_json,
)


class TranslationError(RemotionError):
    pass


class TranslationUnsupported(TranslationError):
    def __init__(self, message: str, *, extension: str | None = None):
        super().__init__(message)
        self.extension = extension


# ---------------------------------------------------------------------------
# Extension execution boundaries


EXTENSION_BOUNDARIES: tuple[dict[str, Any], ...] = (
    {
        "id": "charts",
        "title": "Charts",
        "execution_mode": "native",
        "native_equivalent": "ChartLayer bar/line/area/pie",
        "editable_fields": ["chart", "data", "title", "colors", "progress", "box"],
        "fallback": None,
        "known_differences": "Third-party chart React components are not executed; native chart layer covers static data charts.",
    },
    {
        "id": "shapes-paths",
        "title": "Shapes and SVG paths",
        "execution_mode": "native",
        "native_equivalent": "RectLayer, EllipseLayer, PathLayer, SvgLayer",
        "editable_fields": ["box", "fill", "stroke", "stroke_width", "d", "markup", "trim_start", "trim_end"],
        "fallback": None,
        "known_differences": "Arbitrary shape generators and React SVG trees are not executed.",
    },
    {
        "id": "lottie",
        "title": "Lottie",
        "execution_mode": "managed",
        "native_equivalent": None,
        "editable_fields": ["placement", "transform", "box"],
        "fallback": "frozen",
        "known_differences": "Lottie vector animation is not editable natively; a frozen render provides playback only.",
    },
    {
        "id": "canvas",
        "title": "Canvas drawing",
        "execution_mode": "managed",
        "native_equivalent": None,
        "editable_fields": ["placement", "transform", "box"],
        "fallback": "frozen",
        "known_differences": "Imperative canvas drawing requires the runtime; frozen playback only.",
    },
    {
        "id": "webgl-three",
        "title": "WebGL / Three.js",
        "execution_mode": "managed",
        "native_equivalent": None,
        "editable_fields": ["placement", "transform", "box"],
        "fallback": "frozen",
        "known_differences": "Shaders and WebGL require a browser runtime; frozen playback only.",
    },
    {
        "id": "maps",
        "title": "Maps",
        "execution_mode": "managed",
        "native_equivalent": "Static map image via ImageLayer when pre-rendered",
        "editable_fields": ["placement", "transform", "box", "asset"],
        "fallback": "frozen",
        "known_differences": "No interactive map renderer or network tile fetch; use frozen media or a static image.",
    },
    {
        "id": "third-party",
        "title": "Third-party React components",
        "execution_mode": "managed",
        "native_equivalent": None,
        "editable_fields": ["placement", "transform"],
        "fallback": "frozen",
        "known_differences": "Unknown components require the original runtime or frozen playback.",
    },
)
_EXTENSION_BY_ID = {entry["id"]: entry for entry in EXTENSION_BOUNDARIES}


def extension_boundary(identifier: str) -> dict[str, Any]:
    key = identifier.lower()
    aliases = {
        "chart": "charts",
        "charts-native": "charts",
        "shapes": "shapes-paths",
        "paths": "shapes-paths",
        "three": "webgl-three",
        "webgl": "webgl-three",
        "map": "maps",
        "third-party-package": "third-party",
    }
    key = aliases.get(key, key)
    if key not in _EXTENSION_BY_ID:
        raise RemotionError(f"Unknown extension boundary: {identifier}")
    return copy.deepcopy(_EXTENSION_BY_ID[key])


def extension_report() -> list[dict[str, Any]]:
    return copy.deepcopy(list(EXTENSION_BOUNDARIES))


# ---------------------------------------------------------------------------
# Frozen fallback lifecycle


class FrozenMetadata(Record):
    schema_version: Literal[1] = 1
    composition: str
    source_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_entry: str = "index.tsx"
    media_path: str
    media_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    media_kind: Literal["image", "video", "muxed", "audio"]
    alpha: bool
    has_audio: bool
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: Rational
    duration_in_frames: int = Field(gt=0)
    playback_only: bool = True
    editable_fields: tuple[str, ...] = ("placement",)
    rebakes: int = Field(default=0, ge=0)
    remotion_version: str = REMOTION_VERSION


def _canonical_metadata_json(metadata: FrozenMetadata) -> str:
    data = metadata.model_dump(mode="json")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _frozen_root(root: Path) -> Path:
    return root.resolve() / "motion-media" / "frozen"


def _classify_media(media: Path) -> tuple[str, bool, bool, int | None, int | None]:
    suffix = media.suffix.lower()
    if suffix in (".png", ".webp", ".gif", ".tif", ".tiff", ".bmp"):
        try:
            with Image.open(media) as image:
                width, height = image.size
                alpha = False
                if "A" in image.getbands():
                    alpha_channel = image.getchannel("A")
                    low, _high = alpha_channel.getextrema()
                    alpha = low < 255
                return ("image", alpha, False, width, height)
        except OSError as exc:
            raise RemotionError(f"Cannot read frozen image {media}: {exc}") from exc
    asset = probe("frozen", media.resolve(strict=True))
    streams = set(asset.streams)
    if "video" in streams and "audio" in streams:
        kind = "muxed"
    elif "audio" in streams:
        kind = "audio"
    else:
        kind = "video"
    width = asset.info.width
    height = asset.info.height
    if width is None or height is None:
        if kind == "audio":
            width, height = 1, 1
        else:
            raise RemotionError(f"Frozen media has no video dimensions: {media}")
    alpha = bool(asset.info.alpha) if "video" in streams else False
    return (kind, alpha, "audio" in streams, width, height)


def create_frozen_fallback(
    root: Path | str,
    *,
    composition: str,
    source_fingerprint: str,
    media: Path | str,
    source_entry: str = "index.tsx",
    fps: Rational | int | float | str = 30,
    duration_in_frames: int | None = None,
    width: int | None = None,
    height: int | None = None,
    editable_fields: tuple[str, ...] | list[str] = ("placement",),
    playback_only: bool = True,
    rebakes: int = 0,
    media_kind: str | None = None,
) -> dict[str, Any]:
    """Copy media into a content-addressed frozen artifact with durable metadata."""
    base = Path(root).resolve(strict=True)
    source = Path(media).resolve(strict=True)
    if not source.is_file():
        raise RemotionError(f"Frozen fallback media must be a file: {source}")
    data = source.read_bytes()
    digest = __import__("hashlib").sha256(data).hexdigest()
    detected_kind, detected_alpha, has_audio, detected_width, detected_height = _classify_media(source)
    kind = media_kind or detected_kind
    if kind not in ("image", "video", "muxed", "audio"):
        raise RemotionError(f"Unsupported frozen media kind: {kind}")
    if media_kind is not None and media_kind != detected_kind:
        if not (media_kind == "video" and detected_kind == "image"):
            raise RemotionError(
                f"Frozen media kind mismatch: declared {media_kind}, detected {detected_kind}"
            )
    if not isinstance(fps, Fraction):
        fps = Fraction(str(fps))
    if fps <= 0:
        raise RemotionError("Frozen fps must be positive")
    duration = duration_in_frames if duration_in_frames is not None else 1
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        raise RemotionError("Frozen duration_in_frames must be a positive integer")
    target_width = width if width is not None else detected_width
    target_height = height if height is not None else detected_height
    if target_width is None or target_height is None:
        raise RemotionError("Frozen width and height must be positive")
    if target_width <= 0 or target_height <= 0:
        raise RemotionError("Frozen width and height must be positive")
    metadata = FrozenMetadata(
        composition=composition,
        source_fingerprint=source_fingerprint,
        source_entry=source_entry,
        media_path="",
        media_sha256=digest,
        media_kind=detected_kind,
        alpha=detected_alpha if media_kind is None else (detected_alpha if kind != "audio" else False),
        has_audio=has_audio,
        width=detected_width or target_width,
        height=detected_height or target_height,
        fps=fps,
        duration_in_frames=duration,
        playback_only=bool(playback_only),
        editable_fields=tuple(editable_fields),
        rebakes=rebakes,
    )
    relative_dir = Path("motion-media") / "frozen" / composition / source_fingerprint[:16]
    directory = base / relative_dir
    directory.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower() or ".bin"
    media_name = f"{digest[:16]}{suffix}"
    target_media = directory / media_name
    if target_media.is_file():
        if __import__("hashlib").sha256(target_media.read_bytes()).hexdigest() != digest:
            raise RemotionError(f"Existing frozen media hash mismatch: {target_media}")
    else:
        temporary = directory / f".tmp-{uuid.uuid4().hex}{suffix}"
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target_media)
        finally:
            if temporary.exists():
                temporary.unlink()
    relative_media = target_media.relative_to(base).as_posix()
    metadata = metadata.model_copy(update={"media_path": relative_media})
    metadata_path = directory / f"{digest[:16]}.frozen.json"
    temporary = directory / f".tmp-{uuid.uuid4().hex}.json"
    temporary.write_text(_canonical_metadata_json(metadata) + "\n", encoding="utf8")
    os.replace(temporary, metadata_path)
    return {
        **metadata.model_dump(mode="json"),
        "directory": str(directory),
        "metadata_path": str(metadata_path),
        "media_path": str(target_media),
        "relative_media_path": relative_media,
    }


def load_frozen_artifact(
    root: Path | str, metadata_path: Path | str
) -> tuple[FrozenMetadata, Path, dict[str, Any]]:
    base = Path(root).resolve(strict=True)
    path = Path(metadata_path).resolve(strict=True)
    data = json.loads(path.read_text(encoding="utf8"), parse_constant=_reject_json_constant)
    metadata = FrozenMetadata.model_validate(data)
    media_file = (base / metadata.media_path).resolve()
    if not media_file.is_relative_to(base):
        raise RemotionError("Frozen media path escapes the project root")
    exists = media_file.is_file()
    integrity = False
    if exists:
        integrity = __import__("hashlib").sha256(media_file.read_bytes()).hexdigest() == metadata.media_sha256
    info = {
        "metadata_path": str(path),
        "media_file": str(media_file),
        "media_exists": exists,
        "media_integrity": integrity,
        "metadata": metadata.model_dump(mode="json"),
    }
    return metadata, media_file, info


def frozen_status(
    root: Path | str,
    metadata_path: Path | str,
    *,
    source_fingerprint: str | None = None,
) -> dict[str, Any]:
    base = Path(root).resolve(strict=True)
    metadata, _media_file, info = load_frozen_artifact(base, metadata_path)
    current = source_fingerprint or project_fingerprint(base, metadata.source_entry)
    stale = current != metadata.source_fingerprint
    reasons: list[str] = []
    if stale:
        reasons.append("source fingerprint changed since the frozen render")
    if not info["media_exists"]:
        reasons.append("frozen media file is missing")
    elif not info["media_integrity"]:
        reasons.append("frozen media digest does not match metadata")
    return {
        "stale": stale or not info["media_exists"] or not info["media_integrity"],
        "source_changed": stale,
        "recorded_fingerprint": metadata.source_fingerprint,
        "current_fingerprint": current,
        "media_exists": info["media_exists"],
        "media_integrity": info["media_integrity"],
        "reasons": reasons,
        "playback_only": metadata.playback_only,
        "editable_fields": list(metadata.editable_fields),
    }


def list_frozen(root: Path | str) -> list[dict[str, Any]]:
    base = Path(root).resolve(strict=True)
    reports = []
    current_cache: dict[str, str] = {}
    for path in sorted((base / "motion-media" / "frozen").glob("*/*/*.frozen.json")):
        try:
            metadata, _media, info = load_frozen_artifact(base, path)
        except (RemotionError, ValueError, OSError) as exc:
            reports.append({"metadata_path": str(path), "error": str(exc)})
            continue
        if metadata.source_entry not in current_cache:
            try:
                current_cache[metadata.source_entry] = project_fingerprint(base, metadata.source_entry)
            except RemotionError:
                current_cache[metadata.source_entry] = ""
        status = frozen_status(base, path, source_fingerprint=current_cache[metadata.source_entry])
        reports.append(
            {
                "composition": metadata.composition,
                "metadata_path": str(path),
                "media_path": info["media_file"],
                "alpha": metadata.alpha,
                "has_audio": metadata.has_audio,
                "width": metadata.width,
                "height": metadata.height,
                "fps": str(metadata.fps),
                "duration_in_frames": metadata.duration_in_frames,
                "rebakes": metadata.rebakes,
                **status,
            }
        )
    return reports


def rebake_frozen(
    root: Path | str,
    metadata_path: Path | str,
    media: Path | str,
    *,
    source_entry: str | None = None,
    editable_fields: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Explicitly replace a stale frozen fallback with a new render."""
    base = Path(root).resolve(strict=True)
    old, _media_file, _info = load_frozen_artifact(base, metadata_path)
    entry = source_entry or old.source_entry
    current_fingerprint = project_fingerprint(base, entry)
    created = create_frozen_fallback(
        base,
        composition=old.composition,
        source_fingerprint=current_fingerprint,
        media=media,
        source_entry=entry,
        fps=old.fps,
        duration_in_frames=old.duration_in_frames,
        width=old.width,
        height=old.height,
        editable_fields=editable_fields if editable_fields is not None else old.editable_fields,
        playback_only=old.playback_only,
        rebakes=old.rebakes + 1,
    )
    status = frozen_status(base, created["metadata_path"])
    return {
        **created,
        "previous_metadata_path": str(Path(metadata_path).resolve()),
        "previous_fingerprint": old.source_fingerprint,
        "stale": status["stale"],
        "status": status,
    }


def frozen_playback_plan(metadata_path: Path | str, root: Path | str) -> dict[str, Any]:
    metadata, media_file, _info = load_frozen_artifact(root, metadata_path)
    return {
        "composition": metadata.composition,
        "media_path": str(media_file),
        "media_kind": metadata.media_kind,
        "playback_only": metadata.playback_only,
        "editable_fields": list(metadata.editable_fields),
        "can_rebake": True,
        "note": (
            "A frozen image provides playback only; placement may be edited, "
            "content edits require rebaking through an explicit runtime or native fix."
        ),
    }


# ---------------------------------------------------------------------------
# Static JSX parsing and expression evaluation


@dataclass
class _Attr:
    kind: Literal["string", "expr", "bool"]
    value: Any


@dataclass
class _Element:
    tag: str
    attrs: dict[str, _Attr]
    children: list[_Element | str | _ExprChild] = field(default_factory=list)
    path: str = ""


@dataclass
class _ExprChild:
    expression: str


@dataclass(frozen=True)
class _EvalContext:
    fps: float
    duration_in_frames: int


@dataclass(frozen=True)
class _Template:
    parts: tuple[Any, ...]


_JSX_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$.:-]*")


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _balanced(text: str, pos: int, open_char: str, close_char: str) -> tuple[str, int]:
    if pos >= len(text) or text[pos] != open_char:
        raise TranslationError(f"Expected {open_char} at offset {pos}")
    depth = 0
    quote: str | None = None
    escape = False
    index = pos
    while index < len(text):
        char = text[index]
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                quote = None
        elif char in ("'", '"', "`"):
            quote = char
        elif char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return text[pos + 1 : index], index + 1
        index += 1
    raise TranslationError(f"Unclosed {open_char} starting at offset {pos}")


def _parse_jsx_element(source: str, pos: int) -> tuple[_Element, int]:
    if source[pos] != "<":
        raise TranslationError(f"Expected JSX element at offset {pos}")
    pos += 1
    if source.startswith(">", pos):
        tag = "Fragment"
        pos += 1
        self_closing = False
    else:
        match = _JSX_NAME.match(source, pos)
        if not match:
            raise TranslationError(f"Invalid JSX tag at offset {pos}")
        tag = match.group(0)
        pos = match.end()
        self_closing = False
    attrs: dict[str, _Attr] = {}
    while True:
        pos = _skip_ws(source, pos)
        if pos >= len(source):
            raise TranslationError(f"Unterminated JSX opening tag <{tag}>")
        if source.startswith("/>", pos):
            self_closing = True
            pos += 2
            break
        if source[pos] == ">":
            pos += 1
            break
        if source.startswith("{...", pos):
            raw, pos = _balanced(source, pos, "{", "}")
            attrs["...spread"] = _Attr("expr", raw[3:].strip())
            continue
        attr_match = _JSX_NAME.match(source, pos)
        if not attr_match:
            raise TranslationError(f"Invalid attribute in <{tag}> at offset {pos}")
        name = attr_match.group(0)
        pos = _skip_ws(source, attr_match.end())
        if pos < len(source) and source[pos] == "=":
            pos = _skip_ws(source, pos + 1)
            if pos >= len(source):
                raise TranslationError(f"Missing attribute value for {name}")
            if source[pos] in ("'", '"'):
                quote = source[pos]
                end = source.find(quote, pos + 1)
                if end < 0:
                    raise TranslationError(f"Unterminated attribute string for {name}")
                attrs[name] = _Attr("string", html.unescape(source[pos + 1 : end]))
                pos = end + 1
            elif source[pos] == "{":
                raw, pos = _balanced(source, pos, "{", "}")
                attrs[name] = _Attr("expr", raw.strip())
            else:
                raise TranslationError(f"Unsupported attribute syntax for {name}")
        else:
            attrs[name] = _Attr("bool", True)
    element = _Element(tag, attrs)
    if self_closing:
        return element, pos
    if tag == "Fragment":
        closing = "</>"
    else:
        closing = f"</{tag}>"
    children: list[_Element | str | _ExprChild] = []
    text_buffer: list[str] = []

    def flush_text() -> None:
        if text_buffer:
            raw = "".join(text_buffer)
            text_buffer.clear()
            normalized = re.sub(r"\s+", " ", html.unescape(raw))
            if normalized.strip():
                children.append(normalized.strip())

    while pos < len(source):
        if source.startswith(closing, pos):
            flush_text()
            element.children = children
            return element, pos + len(closing)
        if source[pos] == "<":
            flush_text()
            child, pos = _parse_jsx_element(source, pos)
            children.append(child)
            continue
        if source[pos] == "{":
            flush_text()
            raw, pos = _balanced(source, pos, "{", "}")
            stripped = raw.strip()
            if stripped and not stripped.startswith("/*"):
                children.append(_ExprChild(stripped))
            continue
        text_buffer.append(source[pos])
        pos += 1
    raise TranslationError(f"Unclosed JSX element <{tag}>")


def _find_component_jsx(source: str, composition: str | None) -> tuple[str, str]:
    if source.lstrip().startswith("<"):
        stripped = source.lstrip()
        return "<", stripped
    candidates = []
    if composition:
        candidates.append(composition)
    # Prefer an explicit component match, then the first exported component.
    declaration_starts: list[tuple[int, str]] = []
    for name in candidates:
        match = re.search(
            rf"(?:export\s+)?(?:function\s+{re.escape(name)}\b|(?:const|let|var)\s+{re.escape(name)}(?:\s*:\s*[^=]+)?\s*=)",
            source,
        )
        if match:
            declaration_starts.append((match.start(), name))
    if not declaration_starts:
        for match in re.finditer(
            r"(?:export\s+)?(?:function\s+([A-Z][A-Za-z0-9_]*)\b|(?:const|let|var)\s+([A-Z][A-Za-z0-9_]*)(?:\s*:\s*[^=]+)?\s*=)",
            source,
        ):
            name = match.group(1) or match.group(2)
            declaration_starts.append((match.start(), name))
    if not declaration_starts:
        raise TranslationError("No component declaration with JSX was found")
    start, name = declaration_starts[0]
    tail = source[start:]
    arrow_or_return = re.search(r"(?:=>|return)\s*\(?\s*(?=<[A-Za-z>])", tail)
    if not arrow_or_return:
        raise TranslationError(f"Component {name} does not return static JSX")
    jsx_start = start + arrow_or_return.end()
    prefix = source[start:jsx_start]
    return prefix, source[jsx_start:]


_BODY_UNSUPPORTED = (
    (r"\buse(?!CurrentFrame\b|VideoConfig\b)[A-Z][A-Za-z0-9_]*\s*\(", "React hook requires runtime"),
    (r"\bgetBoundingClientRect\b|\boffsetWidth\b|\boffsetHeight\b|\bscrollWidth\b", "DOM measurement"),
    (r"\bgetComputedStyle\b|\bdocument\.|\bwindow\.", "browser DOM access"),
    (r"\bDate\.now\b|\bMath\.random\b", "non-deterministic runtime value"),
)


def _component_body_issues(prefix: str) -> list[str]:
    issues = []
    for pattern, label in _BODY_UNSUPPORTED:
        if re.search(pattern, prefix):
            issues.append(label)
    return issues


def _split_top_level(text: str, separator: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    escape = False
    start = 0
    for index, char in enumerate(text):
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == separator and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


_NUMBER_RE = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _parse_string_literal(token: str) -> str:
    if token.startswith("`"):
        if "${" in token:
            raise TranslationUnsupported("dynamic template literal")
        return token[1:-1]
    try:
        value = ast.literal_eval(token)
    except (SyntaxError, ValueError) as exc:
        raise TranslationUnsupported(f"invalid string literal: {token}") from exc
    if not isinstance(value, str):
        raise TranslationUnsupported("expected string literal")
    return value


_EASING_MARKER = "__osc_easing__"


def _expr_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TranslationUnsupported(f"{label} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise TranslationUnsupported(f"{label} must be finite")
    return number


def _parse_spring_config(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise TranslationUnsupported("spring config must be a literal object")
    allowed = {"damping", "mass", "stiffness", "overshootClamping"}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise TranslationUnsupported(
            "unsupported spring config keys: " + ", ".join(unknown)
        )
    damping = _expr_number(value.get("damping", 10), "spring damping")
    mass = _expr_number(value.get("mass", 1), "spring mass")
    stiffness = _expr_number(value.get("stiffness", 100), "spring stiffness")
    overshoot = value.get("overshootClamping", False)
    if not isinstance(overshoot, bool):
        raise TranslationUnsupported("spring overshootClamping must be boolean")
    if damping <= 0 or damping > 1e5:
        raise TranslationUnsupported("spring damping must be in (0, 100000]")
    if mass < 0.0001 or mass > 1000:
        raise TranslationUnsupported("spring mass must be in [0.0001, 1000]")
    if stiffness <= 0 or stiffness > 1e6:
        raise TranslationUnsupported("spring stiffness must be in (0, 1e6]")
    zeta = damping / (2.0 * math.sqrt(stiffness * mass))
    if zeta > 1.0 + 1e-9:
        raise TranslationUnsupported(
            "overdamped spring config differs from native dynamics; use a critically "
            "or underdamped config"
        )
    return {
        "damping": damping,
        "mass": mass,
        "stiffness": stiffness,
        "overshootClamping": overshoot,
    }


def _spring_unit(frame: float, fps: float, config: dict[str, Any]) -> float:
    if 1000.0 / fps > 64.0:
        raise TranslationUnsupported(
            "spring timing requires fps >= 15.625 to match Remotion's 64ms simulation step"
        )
    if frame <= 0:
        return 0.0
    k = config["stiffness"] / config["mass"]
    decay = config["damping"] / (2.0 * config["mass"])
    d = decay * decay - k
    t = frame / fps
    if abs(d) < 1e-9:
        delta = math.exp(-decay * t) * (1.0 + decay * t)
    elif d < 0:
        w = math.sqrt(-d)
        delta = math.exp(-decay * t) * (
            math.cos(w * t) + decay / w * math.sin(w * t)
        )
    else:
        fast = -decay - math.sqrt(d)
        slow = k / fast
        delta = (fast * math.exp(slow * t) - slow * math.exp(fast * t)) / (fast - slow)
    value = 1.0 - delta
    return min(value, 1.0) if config["overshootClamping"] else value


def _measure_spring(fps: float, config: dict[str, Any], threshold: float) -> int:
    if threshold <= 0 or threshold >= 1:
        raise TranslationUnsupported(
            "spring durationRestThreshold must be in (0, 1)"
        )
    frame = 0
    while abs(_spring_unit(frame, fps, config) - 1.0) >= threshold:
        frame += 1
        if frame > 1_000_000:
            raise TranslationUnsupported("spring does not settle")
    finished = frame
    index = 0
    while index < 20:
        frame += 1
        if abs(_spring_unit(frame, fps, config) - 1.0) >= threshold:
            index = 0
            finished = frame + 1
        index += 1
    return finished


def _spring_ease(config: dict[str, Any], seconds: float) -> dict[str, Any]:
    if not 0 < seconds <= 120:
        raise TranslationUnsupported("native spring seconds must be in (0, 120]")
    return {
        "kind": "spring",
        "stiffness": config["stiffness"],
        "damping": config["damping"],
        "mass": config["mass"],
        "seconds": seconds,
        "clamp": config["overshootClamping"],
    }


def _parse_frame_offset(expr: str, props: Any, context: _EvalContext | None) -> float:
    text = expr.strip()
    if text == "frame":
        return 0.0
    match = re.match(r"^frame\s*([+-])\s*(.+)$", text)
    if not match:
        raise TranslationUnsupported("spring frame must be frame, frame - N or frame + N")
    amount = _expr_number(
        _eval_expr(match.group(2), props, context), "spring frame offset"
    )
    return amount if match.group(1) == "+" else -amount


def _parse_spring_event(
    text: str, props: Any, context: _EvalContext | None
) -> dict[str, Any]:
    if context is None:
        raise TranslationUnsupported("spring requires composition fps and duration")
    inner, end = _balanced(text, len("spring"), "(", ")")
    if end != len(text):
        raise TranslationUnsupported("spring expression is not standalone")
    inner = inner.strip()
    if not inner.startswith("{"):
        raise TranslationUnsupported("spring requires a literal options object")
    object_text, object_end = _balanced(inner, 0, "{", "}")
    if object_end != len(inner):
        raise TranslationUnsupported("spring options must be a single literal object")
    raw: dict[str, str] = {}
    for entry in _split_top_level(object_text):
        entry = entry.strip()
        if ":" not in entry and re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", entry):
            if entry == "frame" or entry == "fps":
                raw[entry] = entry
                continue
            raise TranslationUnsupported(
                f"spring shorthand option requires a known identifier: {entry}"
            )
        key_text, value_text = _split_object_entry(entry)
        if key_text.startswith(("'", '"')):
            key = _parse_string_literal(key_text)
        elif re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", key_text):
            key = key_text
        else:
            raise TranslationUnsupported(f"unsupported spring option key: {key_text}")
        raw[key] = value_text
    allowed = {
        "frame",
        "fps",
        "config",
        "from",
        "to",
        "durationInFrames",
        "delay",
        "durationRestThreshold",
        "reverse",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise TranslationUnsupported(
            "unsupported spring options: " + ", ".join(unknown)
        )
    if "frame" not in raw:
        raise TranslationUnsupported("spring requires a frame option")
    offset = _parse_frame_offset(raw["frame"], props, context)
    if "fps" in raw:
        fps_text = raw["fps"].strip()
        if fps_text == "fps":
            fps = context.fps
        else:
            fps = _expr_number(_eval_expr(fps_text, props, context), "spring fps")
    else:
        fps = context.fps
    if fps <= 0:
        raise TranslationUnsupported("spring fps must be positive")
    if "config" in raw:
        config = _parse_spring_config(_eval_expr(raw["config"], props, context))
    else:
        config = _parse_spring_config({})
    from_value = (
        _expr_number(_eval_expr(raw["from"], props, context), "spring from")
        if "from" in raw
        else 0.0
    )
    to_value = (
        _expr_number(_eval_expr(raw["to"], props, context), "spring to")
        if "to" in raw
        else 1.0
    )
    delay = (
        _expr_number(_eval_expr(raw["delay"], props, context), "spring delay")
        if "delay" in raw
        else 0.0
    )
    if "reverse" in raw:
        reverse_value = _eval_expr(raw["reverse"], props, context)
        if not isinstance(reverse_value, bool):
            raise TranslationUnsupported("spring reverse must be boolean")
        if reverse_value:
            raise TranslationUnsupported("spring reverse requires runtime")
    duration_frames = None
    if "durationInFrames" in raw:
        duration_frames = _expr_number(
            _eval_expr(raw["durationInFrames"], props, context),
            "spring durationInFrames",
        )
        if duration_frames <= 0:
            raise TranslationUnsupported("spring durationInFrames must be positive")
    threshold = 0.005
    if "durationRestThreshold" in raw:
        threshold = _expr_number(
            _eval_expr(raw["durationRestThreshold"], props, context),
            "spring durationRestThreshold",
        )
    start = delay - offset
    if from_value == to_value or start >= context.duration_in_frames:
        return {"kind": "static", "value": from_value}
    if duration_frames is None:
        end_at = float(context.duration_in_frames + abs(start) + 1.0)
        seconds = (end_at - start) / fps
        ease = _spring_ease(config, seconds)
    else:
        natural = _measure_spring(fps, config, threshold)
        if natural <= 0:
            return {"kind": "static", "value": to_value}
        end_at = start + duration_frames
        seconds = float(natural) / fps
        ease = _spring_ease(config, seconds)
    return {
        "kind": "track",
        "keys": [
            {"at": float(start), "value": float(from_value), "ease": ease},
            {"at": float(end_at), "value": float(to_value), "ease": "linear"},
        ],
        "extrapolate": "clamp",
    }


def _parse_easing(
    text: str, props: Any, context: _EvalContext | None
) -> Any:
    text = text.strip()
    if text == "Easing.linear":
        return "linear"
    if text == "Easing.ease":
        return {"kind": "bezier", "x1": 0.42, "y1": 0.0, "x2": 1.0, "y2": 1.0}
    if text == "Easing.step1":
        return "hold"
    wrapper = re.match(r"^Easing\.(in|out|inOut)\(\s*Easing\.cubic\s*\)$", text)
    if wrapper:
        return {"in": "in", "out": "out", "inOut": "in-out"}[wrapper.group(1)]
    if text.startswith("Easing.bezier("):
        inner, end = _balanced(text, len("Easing.bezier"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("Easing.bezier expression is not standalone")
        args = _split_top_level(inner)
        if len(args) != 4:
            raise TranslationUnsupported("Easing.bezier requires four control values")
        values = [
            _expr_number(_eval_expr(arg, props, context), "Easing.bezier argument")
            for arg in args
        ]
        x1, y1, x2, y2 = values
        if not (0 <= x1 <= 1 and 0 <= x2 <= 1):
            raise TranslationUnsupported(
                "Easing.bezier x control points must be in [0, 1]"
            )
        return {"kind": "bezier", "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if text.startswith("Easing.spring("):
        inner, end = _balanced(text, len("Easing.spring"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("Easing.spring expression is not standalone")
        options_text = inner.strip()
        if options_text:
            options = _eval_expr(options_text, props, context)
            if not isinstance(options, dict):
                raise TranslationUnsupported(
                    "Easing.spring options must be a literal object"
                )
        else:
            options = {}
        options = dict(options)
        allow_tail = options.pop("allowTail", False)
        if not isinstance(allow_tail, bool):
            raise TranslationUnsupported("Easing.spring allowTail must be boolean")
        if allow_tail:
            raise TranslationUnsupported("Easing.spring allowTail requires runtime")
        threshold = _expr_number(
            options.pop("durationRestThreshold", 0.005),
            "Easing.spring durationRestThreshold",
        )
        config = _parse_spring_config(options)
        natural = _measure_spring(30.0, config, threshold)
        return _spring_ease(config, float(natural) / 30.0)
    raise TranslationUnsupported(f"unsupported easing expression: {text[:80]}")


def _parse_template_literal(
    text: str, props: Any, context: _EvalContext | None
) -> _Template:
    body = text[1:-1]
    parts: list[Any] = []
    buffer: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            buffer.append(body[index + 1])
            index += 2
            continue
        if char == "$" and index + 1 < len(body) and body[index + 1] == "{":
            if buffer:
                parts.append("".join(buffer))
                buffer = []
            inner, end = _balanced(body, index + 1, "{", "}")
            value = _eval_expr(inner, props, context)
            if isinstance(value, bool) or not (
                isinstance(value, (str, int, float))
                or (
                    isinstance(value, dict)
                    and value.get("kind") in ("track", "color_track")
                )
            ):
                raise TranslationUnsupported(
                    "template expression must resolve to a string, number or track"
                )
            parts.append(value)
            index = end
            continue
        buffer.append(char)
        index += 1
    if buffer:
        parts.append("".join(buffer))
    return _Template(tuple(parts))


def _interpolate_options(options: Any) -> tuple[Any, str]:
    if not isinstance(options, dict):
        raise TranslationUnsupported("interpolate options must be a literal object")
    allowed = {"easing", "extrapolateLeft", "extrapolateRight"}
    unknown = sorted(set(options) - allowed)
    if unknown:
        raise TranslationUnsupported(
            "unsupported interpolate options: " + ", ".join(unknown)
        )
    left = options.get("extrapolateLeft", "extend")
    right = options.get("extrapolateRight", "extend")
    if left == "identity" or right == "identity":
        raise TranslationUnsupported("interpolate extrapolation option is not translated")
    if left not in ("clamp", "extend") or right not in ("clamp", "extend"):
        raise TranslationUnsupported("unsupported interpolate extrapolation")
    extrapolate = "clamp" if left == "clamp" and right == "clamp" else "linear"
    ease: Any = "linear"
    if "easing" in options and options["easing"] is not None:
        value = options["easing"]
        if not (isinstance(value, dict) and _EASING_MARKER in value):
            raise TranslationUnsupported(
                "interpolate easing must be a static Easing expression"
            )
        ease = value[_EASING_MARKER]
    return ease, extrapolate


def _eval_interpolate(
    inner: str, props: Any, context: _EvalContext | None, *, colors: bool
) -> dict[str, Any]:
    args = _split_top_level(inner)
    if len(args) < 3 or len(args) > 4:
        raise TranslationUnsupported(
            "interpolate requires frame, input range and output range"
        )
    if args[0].strip() != "frame":
        raise TranslationUnsupported("interpolate must use the component frame")
    inputs = _eval_expr(args[1], props, context)
    outputs = _eval_expr(args[2], props, context)
    if (
        not isinstance(inputs, list)
        or not isinstance(outputs, list)
        or len(inputs) != len(outputs)
        or len(inputs) < 2
        or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in inputs
        )
    ):
        raise TranslationUnsupported("interpolate ranges must be numeric arrays")
    if colors:
        if not all(isinstance(v, str) for v in outputs):
            raise TranslationUnsupported(
                "interpolateColors output range must be color strings"
            )
    elif not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in outputs
    ):
        raise TranslationUnsupported("interpolate ranges must be numeric arrays")
    if any(a >= b for a, b in zip(inputs, inputs[1:], strict=False)):
        raise TranslationUnsupported("interpolate input range must increase")
    ease: Any = "linear"
    extrapolate = "clamp"
    if len(args) == 4:
        ease, extrapolate = _interpolate_options(
            _eval_expr(args[3], props, context)
        )
    keys = []
    for index, (at, value) in enumerate(zip(inputs, outputs, strict=True)):
        keys.append(
            {
                "at": float(at),
                "value": str(value) if colors else float(value),
                "ease": ease if index < len(inputs) - 1 else "linear",
            }
        )
    return {
        "kind": "color_track" if colors else "track",
        "keys": keys,
        "extrapolate": extrapolate,
    }


def _split_binary(text: str) -> tuple[str, str, str] | None:
    """Find the rightmost top-level +/- then */ operator for static arithmetic."""
    for operators in ("+-", "*/"):
        depth = 0
        quote: str | None = None
        escape = False
        found: int | None = None
        for index, char in enumerate(text):
            if quote is not None:
                if escape:
                    escape = False
                elif char == "\\" and quote != "`":
                    escape = True
                elif char == quote:
                    quote = None
                continue
            if char in ("'", '"', "`"):
                quote = char
                continue
            if char in "([{":
                depth += 1
                continue
            if char in ")]}":
                depth = max(0, depth - 1)
                continue
            if depth or char not in operators:
                continue
            previous = index - 1
            while previous >= 0 and text[previous].isspace():
                previous -= 1
            if previous < 0 or text[previous] in "+-*/(,{[:?=<>!&|":
                continue
            found = index
        if found is not None:
            left = text[:found].strip()
            right = text[found + 1 :].strip()
            if left and right:
                return text[found], left, right
    return None


def _is_numeric_value(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _apply_binary(operator: str, left: Any, right: Any, label: str) -> Any:
    left_ok = _is_numeric_value(left) or _scalar_is_track(left)
    right_ok = _is_numeric_value(right) or _scalar_is_track(right)
    if not (left_ok and right_ok):
        raise TranslationUnsupported(
            f"arithmetic expression requires numbers or tracks: {label[:80]}"
        )
    try:
        if operator == "+":
            return _scalar_add(left, right, "arithmetic expression")
        if operator == "-":
            return _scalar_sub(left, right, "arithmetic expression")
        if operator == "*":
            return _scalar_mul(left, right, "arithmetic expression")
        if operator == "/":
            if _scalar_is_track(right) or float(right) == 0.0:
                raise TranslationUnsupported(
                    "division requires a non-zero static divisor"
                )
            factor = float(right)
            return _scalar_map(
                left,
                lambda value: value / factor,
                "arithmetic expression",
            )
    except TranslationUnsupported:
        raise
    except (TypeError, ValueError) as exc:
        raise TranslationUnsupported(f"invalid arithmetic expression: {exc}") from exc
    raise TranslationUnsupported(f"unsupported arithmetic operator: {operator}")


def _eval_expr(
    expr: str,
    props: dict[str, Any] | None = None,
    context: _EvalContext | None = None,
) -> Any:
    text = expr.strip()
    if not text:
        raise TranslationUnsupported("empty expression")
    while text.startswith("(") and text.endswith(")"):
        inner, end = _balanced(text, 0, "(", ")")
        if end == len(text):
            text = inner.strip()
        else:
            break
    if text.startswith("/*") or text.startswith("//"):
        raise TranslationUnsupported("comment expression")
    binary = _split_binary(text)
    if binary is not None:
        operator, left_text, right_text = binary
        left_value = _eval_expr(left_text, props, context)
        right_value = _eval_expr(right_text, props, context)
        return _apply_binary(operator, left_value, right_value, text)
    if text.startswith("staticFile("):
        inner, end = _balanced(text, len("staticFile"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("staticFile expression is not standalone")
        value = _eval_expr(inner, props, context)
        if not isinstance(value, str):
            raise TranslationUnsupported("staticFile requires a string path")
        return value
    if text.startswith("interpolate("):
        inner, end = _balanced(text, len("interpolate"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("interpolate expression is not standalone")
        return _eval_interpolate(inner, props, context, colors=False)
    if text.startswith("interpolateColors("):
        inner, end = _balanced(text, len("interpolateColors"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported(
                "interpolateColors expression is not standalone"
            )
        return _eval_interpolate(inner, props, context, colors=True)
    if text.startswith("spring("):
        return _parse_spring_event(text, props, context)
    if text.startswith("Easing."):
        return {_EASING_MARKER: _parse_easing(text, props, context)}
    if text.startswith("["):
        inner, end = _balanced(text, 0, "[", "]")
        if end != len(text):
            raise TranslationUnsupported("array expression is not standalone")
        return [_eval_expr(item, props, context) for item in _split_top_level(inner)]
    if text.startswith("{"):
        inner, end = _balanced(text, 0, "{", "}")
        if end != len(text):
            raise TranslationUnsupported("object expression is not standalone")
        result: dict[str, Any] = {}
        for entry in _split_top_level(inner):
            entry = entry.strip()
            if ":" not in entry and re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", entry):
                key_text, value_text = entry, entry
            else:
                key_text, value_text = _split_object_entry(entry)
            if key_text.startswith(("'", '"')):
                key = _parse_string_literal(key_text)
            elif re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", key_text):
                key = key_text
            else:
                raise TranslationUnsupported(f"unsupported object key: {key_text}")
            result[key] = _eval_expr(value_text, props, context)
        return result
    if text[0] in ("'", '"', "`"):
        if len(text) >= 2 and text[-1] == text[0]:
            if text[0] == "`" and "${" in text:
                return _parse_template_literal(text, props, context)
            # Ensure the literal ends at its matching quote, not earlier.
            quote = text[0]
            escape = False
            for index in range(1, len(text) - 1):
                if escape:
                    escape = False
                elif text[index] == "\\":
                    escape = True
                elif text[index] == quote:
                    raise TranslationUnsupported("concatenated string expressions are not supported")
            return _parse_string_literal(text)
        raise TranslationUnsupported("unterminated string literal")
    if _NUMBER_RE.match(text):
        return float(text) if any(char in text for char in ".eE") else int(text)
    if text in ("true", "True"):
        return True
    if text in ("false", "False"):
        return False
    if text in ("null", "undefined", "None"):
        return None
    if re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)+$", text):
        raise TranslationUnsupported("dynamic property expression requires runtime")
    raise TranslationUnsupported(f"unsupported JSX expression: {text[:120]}")


def _split_object_entry(entry: str) -> tuple[str, str]:
    depth = 0
    quote: str | None = None
    escape = False
    for index, char in enumerate(entry):
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ":" and depth == 0:
            return entry[:index].strip(), entry[index + 1 :].strip()
    raise TranslationUnsupported(f"unsupported object entry: {entry[:80]}")


def _attr_value(
    attrs: dict[str, _Attr],
    name: str,
    default: Any = None,
    *,
    context: _EvalContext | None = None,
) -> Any:
    if name not in attrs:
        return default
    attr = attrs[name]
    if attr.kind == "string":
        return attr.value
    if attr.kind == "bool":
        return bool(attr.value)
    return _eval_expr(attr.value, context=context)


def _attr_number(
    attrs: dict[str, _Attr],
    name: str,
    default: float | None = None,
    *,
    context: _EvalContext | None = None,
) -> float:
    value = _attr_value(attrs, name, default, context=context)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if value is None and default is not None:
            return float(default)
        raise TranslationUnsupported(f"attribute {name} must be numeric")
    return value


def _attr_integer(
    attrs: dict[str, _Attr],
    name: str,
    default: int | None = None,
    *,
    context: _EvalContext | None = None,
) -> int:
    value = _attr_number(attrs, name, default, context=context)
    if not float(value).is_integer():
        raise TranslationUnsupported(f"attribute {name} must be an integer frame")
    return int(value)


def _attr_box(
    attrs: dict[str, _Attr], style: dict[str, Any], width: int, height: int
) -> dict[str, float]:
    def length(value: Any, total: int) -> float:
        if isinstance(value, bool):
            raise TranslationUnsupported("box length cannot be boolean")
        if isinstance(value, (int, float)):
            return float(value) / float(total)
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("%"):
                return float(text[:-1]) / 100.0
            if text.endswith("px"):
                return float(text[:-2]) / float(total)
        raise TranslationUnsupported(f"unsupported box length: {value!r}")

    x = length(style["left"], width) if "left" in style else None
    y = length(style["top"], height) if "top" in style else None
    w = length(style["width"], width) if "width" in style else None
    h = length(style["height"], height) if "height" in style else None
    if x is None:
        x = 0.0
    if y is None:
        y = 0.0
    if w is None:
        w = 1.0 - x
    if h is None:
        h = 1.0 - y
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > 1.000001 or y + h > 1.000001:
        raise TranslationUnsupported("style box must fit inside the normalized canvas")
    return {"x": x, "y": y, "width": w, "height": h}


_SUPPORTED_STYLE_KEYS = {
    "backgroundColor",
    "background",
    "color",
    "fontSize",
    "fontWeight",
    "fontFamily",
    "fontStyle",
    "textAlign",
    "lineHeight",
    "letterSpacing",
    "opacity",
    "left",
    "top",
    "width",
    "height",
    "borderRadius",
    "objectFit",
    "padding",
    "display",
    "position",
    "overflow",
    "transform",
    "transformOrigin",
}
_LAYOUT_ONLY_STYLE_KEYS = {"padding", "display", "position", "overflow"}


def _attr_style(
    attrs: dict[str, _Attr], *, context: _EvalContext | None = None
) -> dict[str, Any]:
    if "style" not in attrs:
        return {}
    value = _attr_value(attrs, "style", context=context)
    if not isinstance(value, dict):
        raise TranslationUnsupported("style attribute must be a literal object")
    for key in value:
        if key not in _SUPPORTED_STYLE_KEYS:
            raise TranslationUnsupported(f"unsupported style property: {key}")
    return value


def _track_same_timing(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("extrapolate", "clamp") != right.get("extrapolate", "clamp"):
        return False
    lk = left.get("keys") or []
    rk = right.get("keys") or []
    if len(lk) != len(rk):
        return False
    return all(
        a.get("at") == b.get("at")
        and a.get("ease", "linear") == b.get("ease", "linear")
        for a, b in zip(lk, rk, strict=False)
    )


def _scalar_is_track(value: Any) -> bool:
    return isinstance(value, dict) and value.get("kind") == "track"


def _track_value_track(track: dict[str, Any], transform, label: str) -> dict[str, Any]:
    keys = []
    for key in track.get("keys") or []:
        value = transform(float(key["value"]))
        if not math.isfinite(value):
            raise TranslationUnsupported(f"{label} results in a non-finite value")
        keys.append(
            {
                "at": float(key["at"]),
                "value": float(value),
                "ease": key.get("ease", "linear"),
            }
        )
    result = {"kind": "track", "keys": keys}
    if "extrapolate" in track:
        result["extrapolate"] = track["extrapolate"]
    return result


def _scalar_map(value: Any, transform, label: str) -> Any:
    if _scalar_is_track(value):
        return _track_value_track(value, transform, label)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TranslationUnsupported(f"{label} must be numeric or a track")
    result = transform(float(value))
    if not math.isfinite(result):
        raise TranslationUnsupported(f"{label} results in a non-finite value")
    return result


def _scalar_add(left: Any, right: Any, label: str) -> Any:
    lt, rt = _scalar_is_track(left), _scalar_is_track(right)
    if not lt and not rt:
        return float(left) + float(right)
    if lt and not rt:
        return _scalar_map(left, lambda v: v + float(right), label)
    if rt and not lt:
        return _scalar_map(right, lambda v: v + float(left), label)
    if not _track_same_timing(left, right):
        raise TranslationUnsupported(
            f"{label}: animated components have incompatible key timing"
        )
    keys = []
    for a, b in zip(
        left.get("keys") or [], right.get("keys") or [], strict=True
    ):
        keys.append(
            {
                "at": float(a["at"]),
                "value": float(a["value"]) + float(b["value"]),
                "ease": a.get("ease", "linear"),
            }
        )
    return {
        "kind": "track",
        "keys": keys,
        "extrapolate": left.get("extrapolate", "clamp"),
    }


def _scalar_sub(left: Any, right: Any, label: str) -> Any:
    return _scalar_add(
        left, _scalar_map(right, lambda v: -v, label), label
    )


def _scalar_mul(left: Any, right: Any, label: str) -> Any:
    lt, rt = _scalar_is_track(left), _scalar_is_track(right)
    if lt and rt:
        raise TranslationUnsupported(
            f"{label}: multiplying animated components requires runtime"
        )
    if lt:
        factor = float(right)
        return _scalar_map(left, lambda v: v * factor, label)
    if rt:
        factor = float(left)
        return _scalar_map(right, lambda v: v * factor, label)
    return float(left) * float(right)


def _scalar_equal(left: Any, right: Any) -> bool:
    lt, rt = _scalar_is_track(left), _scalar_is_track(right)
    if lt != rt:
        return False
    if not lt:
        return float(left) == float(right)
    if not _track_same_timing(left, right):
        return False
    return all(
        float(a["value"]) == float(b["value"])
        for a, b in zip(
            left.get("keys") or [], right.get("keys") or [], strict=True
        )
    )


def _transform_origin(
    raw: Any, box: dict[str, float], width: int, height: int
) -> tuple[float, float]:
    if raw is None:
        return (box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
    if not isinstance(raw, str):
        raise TranslationUnsupported("transformOrigin must be a static string")
    tokens = [token.strip().lower() for token in raw.split() if token.strip()]
    if not tokens or len(tokens) > 2:
        raise TranslationUnsupported("unsupported transformOrigin")
    if len(tokens) == 1:
        token = tokens[0]
        if token in ("left", "center", "right"):
            x_token, y_token = token, "center"
        elif token in ("top", "bottom"):
            x_token, y_token = "center", token
        else:
            raise TranslationUnsupported("single transformOrigin must be a keyword")
    else:
        first, second = tokens
        if first in ("top", "bottom"):
            if second in ("top", "bottom"):
                raise TranslationUnsupported("unsupported transformOrigin")
            x_token, y_token = second, first
        else:
            x_token, y_token = first, second
        if x_token in ("top", "bottom") or y_token in ("left", "right"):
            raise TranslationUnsupported("unsupported transformOrigin axis order")

    def resolve(token: str, *, horizontal: bool) -> float:
        if horizontal:
            keywords = {"left": 0.0, "center": 0.5, "right": 1.0}
            start, span, total = box["x"], box["width"], width
        else:
            keywords = {"top": 0.0, "center": 0.5, "bottom": 1.0}
            start, span, total = box["y"], box["height"], height
        if token in keywords:
            return start + keywords[token] * span
        match = re.match(
            r"^(-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(%|px)$", token
        )
        if not match:
            raise TranslationUnsupported(f"unsupported transformOrigin token: {token}")
        number = float(match.group(1))
        if not math.isfinite(number):
            raise TranslationUnsupported("transformOrigin must be finite")
        if match.group(2) == "%":
            return start + (number / 100.0) * span
        return start + number / float(total)

    origin_x = resolve(x_token, horizontal=True)
    origin_y = resolve(y_token, horizontal=False)
    if not (0.0 <= origin_x <= 1.0 and 0.0 <= origin_y <= 1.0):
        raise TranslationUnsupported("transformOrigin must stay inside the canvas")
    return origin_x, origin_y


def _transform_length(
    raw: str,
    dynamic: list[Any],
    *,
    units: dict[str, float],
    default_unit: str | None,
    allow_zero_unitless: bool,
    label: str,
) -> Any:
    sentinel = re.match(r"^\x00(\d+)\x00([A-Za-z%]*)$", raw)
    if sentinel:
        index = int(sentinel.group(1))
        if not 0 <= index < len(dynamic):
            raise TranslationUnsupported("invalid transform expression index")
        suffix = sentinel.group(2).lower()
        value = dynamic[index]
        if suffix:
            if suffix not in units:
                raise TranslationUnsupported(f"{label}: unsupported CSS unit {suffix}")
            factor = units[suffix]
        elif default_unit is not None:
            factor = units[default_unit]
        else:
            raise TranslationUnsupported(f"{label} requires a CSS unit")
        if _scalar_is_track(value):
            return _scalar_map(value, lambda v: v * factor, label)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TranslationUnsupported(f"{label} template value must be numeric")
        number = float(value)
        if not math.isfinite(number):
            raise TranslationUnsupported(f"{label} must be finite")
        return number * factor
    match = re.match(
        r"^(-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-z%]*)$", raw
    )
    if not match:
        raise TranslationUnsupported(f"{label}: unsupported CSS value {raw!r}")
    number = float(match.group(1))
    if not math.isfinite(number):
        raise TranslationUnsupported(f"{label} must be finite")
    suffix = match.group(2).lower()
    if suffix:
        if suffix not in units:
            raise TranslationUnsupported(f"{label}: unsupported CSS unit {suffix}")
        return number * units[suffix]
    if number == 0 and allow_zero_unitless:
        return 0.0
    if default_unit is not None:
        return number * units[default_unit]
    raise TranslationUnsupported(f"{label} requires a CSS unit")


def _apply_similarity_vector(
    scale: Any, rotation: Any, tx: Any, ty: Any, *, label: str
) -> tuple[Any, Any]:
    if (
        not _scalar_is_track(tx)
        and not _scalar_is_track(ty)
        and float(tx) == 0.0
        and float(ty) == 0.0
    ):
        return 0.0, 0.0
    if _scalar_is_track(rotation):
        raise TranslationUnsupported(
            f"{label}: animated rotation before translate requires runtime"
        )
    if float(rotation) == 0.0:
        if not _scalar_is_track(scale) and float(scale) == 1.0:
            return tx, ty
        return (
            _scalar_mul(scale, tx, label),
            _scalar_mul(scale, ty, label),
        )
    angle = math.radians(float(rotation))
    cos_a = math.cos(angle)
    sin_a = math.sin(angle)
    x_term = _scalar_sub(
        _scalar_mul(tx, cos_a, label), _scalar_mul(ty, sin_a, label), label
    )
    y_term = _scalar_add(
        _scalar_mul(tx, sin_a, label), _scalar_mul(ty, cos_a, label), label
    )
    return _scalar_mul(scale, x_term, label), _scalar_mul(scale, y_term, label)


def _css_transform(
    value: Any,
    *,
    box: dict[str, float],
    origin_x: float,
    origin_y: float,
    width: int,
    height: int,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        parts: list[Any] = [value]
    elif isinstance(value, _Template):
        parts = list(value.parts)
    else:
        raise TranslationUnsupported(
            "transform must be a static CSS string or template literal"
        )
    dynamic: list[Any] = []
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
            continue
        if isinstance(part, bool) or not (
            isinstance(part, (int, float))
            or (isinstance(part, dict) and part.get("kind") == "track")
        ):
            raise TranslationUnsupported(
                "transform template values must be numeric or tracks"
            )
        if isinstance(part, float) and not math.isfinite(part):
            raise TranslationUnsupported("transform template value must be finite")
        index = len(dynamic)
        dynamic.append(part)
        chunks.append(f"\x00{index}\x00")
    text = "".join(chunks).strip()
    if not text or text.lower() == "none":
        return None
    functions: list[tuple[str, list[str]]] = []
    position = 0
    pattern = re.compile(r"\s*([A-Za-z]+)\(([^()]*)\)\s*")
    while position < len(text):
        match = pattern.match(text, position)
        if not match:
            raise TranslationUnsupported(
                f"unsupported CSS transform expression: {text[:100]}"
            )
        args = _split_top_level(match.group(2))
        if not args or any(not arg.strip() for arg in args):
            raise TranslationUnsupported(
                "CSS transform function requires arguments"
            )
        functions.append((match.group(1), [arg.strip() for arg in args]))
        position = match.end()
    if not functions:
        return None
    translate_x: Any = 0.0
    translate_y: Any = 0.0
    prefix_scale: Any = 1.0
    prefix_rotation: Any = 0.0
    for name, args in functions:
        if name in ("translate", "translateX", "translateY"):
            if name == "translate":
                if len(args) not in (1, 2):
                    raise TranslationUnsupported(
                        "CSS translate requires one or two values"
                    )
                tx = _transform_length(
                    args[0],
                    dynamic,
                    units={"px": 1.0, "%": box["width"] * width / 100.0},
                    default_unit=None,
                    allow_zero_unitless=True,
                    label="CSS translateX",
                )
                ty = (
                    _transform_length(
                        args[1],
                        dynamic,
                        units={"px": 1.0, "%": box["height"] * height / 100.0},
                        default_unit=None,
                        allow_zero_unitless=True,
                        label="CSS translateY",
                    )
                    if len(args) == 2
                    else 0.0
                )
            elif name == "translateX":
                if len(args) != 1:
                    raise TranslationUnsupported("CSS translateX requires one value")
                tx = _transform_length(
                    args[0],
                    dynamic,
                    units={"px": 1.0, "%": box["width"] * width / 100.0},
                    default_unit=None,
                    allow_zero_unitless=True,
                    label="CSS translateX",
                )
                ty = 0.0
            else:
                if len(args) != 1:
                    raise TranslationUnsupported("CSS translateY requires one value")
                tx = 0.0
                ty = _transform_length(
                    args[0],
                    dynamic,
                    units={"px": 1.0, "%": box["height"] * height / 100.0},
                    default_unit=None,
                    allow_zero_unitless=True,
                    label="CSS translateY",
                )
            prefix_tx, prefix_ty = _apply_similarity_vector(
                prefix_scale, prefix_rotation, tx, ty, label="CSS translate"
            )
            translate_x = _scalar_add(translate_x, prefix_tx, "CSS translate")
            translate_y = _scalar_add(translate_y, prefix_ty, "CSS translate")
        elif name == "scale":
            if len(args) not in (1, 2):
                raise TranslationUnsupported("CSS scale requires one or two values")
            sx = _transform_length(
                args[0],
                dynamic,
                units={"": 1.0, "%": 0.01},
                default_unit="",
                allow_zero_unitless=True,
                label="CSS scale",
            )
            if len(args) == 2:
                sy = _transform_length(
                    args[1],
                    dynamic,
                    units={"": 1.0, "%": 0.01},
                    default_unit="",
                    allow_zero_unitless=True,
                    label="CSS scale",
                )
                if not _scalar_equal(sx, sy):
                    raise TranslationUnsupported(
                        "non-uniform CSS scale requires runtime"
                    )
            prefix_scale = _scalar_mul(prefix_scale, sx, "CSS scale")
        elif name == "rotate":
            if len(args) != 1:
                raise TranslationUnsupported("CSS rotate requires one value")
            angle = _transform_length(
                args[0],
                dynamic,
                units={"deg": 1.0, "rad": 180.0 / math.pi, "turn": 360.0},
                default_unit=None,
                allow_zero_unitless=True,
                label="CSS rotate",
            )
            prefix_rotation = _scalar_add(prefix_rotation, angle, "CSS rotation")
        else:
            raise TranslationUnsupported(
                f"unsupported CSS transform function: {name}"
            )
    native_rotation = _scalar_map(prefix_rotation, lambda v: -v, "CSS rotation")

    def validate_scale(value: float) -> float:
        if value < 0 or value > 64:
            raise TranslationUnsupported("CSS scale must be in [0, 64]")
        # Picture requires strictly positive scale; CSS scale(0) collapses to
        # the smallest representable scale at the same pivot.
        return 0.0001 if value == 0 else value

    if _scalar_is_track(prefix_scale):
        prefix_scale = _track_value_track(prefix_scale, validate_scale, "CSS scale")
    else:
        prefix_scale = validate_scale(float(prefix_scale))
    x_value = _scalar_map(
        _scalar_add(translate_x, origin_x * width, "CSS transform position"),
        lambda v: v / width,
        "CSS transform position",
    )
    y_value = _scalar_map(
        _scalar_add(translate_y, origin_y * height, "CSS transform position"),
        lambda v: v / height,
        "CSS transform position",
    )
    return {
        "x": x_value,
        "y": y_value,
        "scale": prefix_scale,
        "rotation": native_rotation,
        "anchor_x": origin_x,
        "anchor_y": origin_y,
    }


def _slug(tag: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", tag).strip("_") or "node"


_EDITABLE_FIELDS = {
    "solid": ["color", "box", "transform", "opacity", "blend"],
    "rect": ["box", "fill", "radius", "stroke", "transform", "opacity"],
    "ellipse": ["box", "fill", "stroke", "transform", "opacity"],
    "text": ["text", "box", "font_family", "size", "weight", "color", "align", "transform"],
    "image": ["asset", "fit", "box", "transform", "opacity"],
    "video": ["asset", "fit", "box", "source_start", "volume", "loop", "transform"],
    "audio": ["asset", "source_start", "volume", "fade_in_frames", "fade_out_frames"],
    "chart": ["chart", "data", "title", "colors", "progress", "box"],
    "group": ["children", "enabled", "from_frame"],
    "sequence": ["children", "from_frame", "duration_in_frames", "trim_start"],
    "series": ["items", "from_frame", "duration_in_frames"],
    "loop": ["children", "loop_duration_in_frames", "times"],
    "freeze": ["children", "frame"],
}


def _extension_for_tag(tag: str) -> str:
    lowered = tag.lower()
    if "lottie" in lowered:
        return "lottie"
    if lowered in ("canvas",):
        return "canvas"
    if "three" in lowered or "webgl" in lowered:
        return "webgl-three"
    if "map" in lowered and "mapping" not in lowered:
        return "maps"
    if "chart" in lowered:
        return "charts"
    return "third-party"


def _infer_prop(name: str, value: Any) -> PropSpec:
    if isinstance(value, bool):
        return PropSpec(type="boolean", default=value)
    if isinstance(value, int):
        return PropSpec(type="integer", default=value)
    if isinstance(value, float):
        return PropSpec(type="number", default=value)
    if isinstance(value, str):
        return PropSpec(type="string", default=value)
    if isinstance(value, list):
        return PropSpec(type="array", default=value)
    if isinstance(value, dict):
        return PropSpec(type="object", default=value)
    return PropSpec(type="string", default=str(value))


class _Translator:
    def __init__(
        self,
        *,
        composition: str,
        width: int,
        height: int,
        fps: int | float | str,
        duration_in_frames: int,
        props: dict[str, Any] | None,
        source_fingerprint: str,
    ):
        self.composition = composition
        self.width = width
        self.height = height
        self.fps = fps
        self.duration = duration_in_frames
        self.context = _EvalContext(
            fps=float(Fraction(str(fps))), duration_in_frames=duration_in_frames
        )
        self.props = dict(props or {})
        self.source_fingerprint = source_fingerprint
        self.counter = 0
        self.layers: list[Any] = []
        self.translated: list[dict[str, Any]] = []
        self.unsupported: list[dict[str, Any]] = []
        self.live_subtrees: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.props_specs: dict[str, PropSpec] = {}
        self.assets: list[Any] = []
        self._asset_ids: dict[tuple[str, str], str] = {}
        self.whole_required = False
        self.body_issues: list[str] = []
        self.extensions_seen: list[str] = []

    def _new_id(self, tag: str) -> str:
        identifier = f"jsx_{self.counter:03d}_{_slug(tag)}"
        self.counter += 1
        return identifier

    def _record(self, tag: str, path: str, layer: Any) -> Any:
        self.translated.append(
            {
                "path": path,
                "tag": tag,
                "layer_id": layer.id,
                "kind": layer.kind,
                "editable_fields": _EDITABLE_FIELDS.get(layer.kind, []),
            }
        )
        return layer

    def _unsupported(self, element: _Element, path: str, reason: str, *, separable: bool) -> None:
        extension = _extension_for_tag(element.tag)
        boundary = _EXTENSION_BY_ID.get(extension)
        if boundary and boundary["id"] in ("lottie", "canvas", "webgl-three", "maps", "third-party"):
            if boundary["id"] not in self.extensions_seen:
                self.extensions_seen.append(boundary["id"])
        entry = {
            "path": path,
            "tag": element.tag,
            "extension": extension,
            "reason": reason,
            "separable": separable,
        }
        self.unsupported.append(entry)
        if separable:
            self.live_subtrees.append(
                {
                    **entry,
                    "execution_mode": boundary["execution_mode"] if boundary else "managed",
                    "fallback": boundary["fallback"] if boundary else "frozen",
                    "editable_fields": boundary["editable_fields"] if boundary else ["placement"],
                    "timing": {"start_frame": 0, "parent": path},
                }
            )
        else:
            self.whole_required = True

    def _asset(self, path_value: str, kind: str) -> str:
        if path_value.startswith(("http://", "https://", "data:", "//")):
            raise TranslationUnsupported("remote media URLs are not supported; use local declared assets")
        relative = path_value.lstrip("/")
        if "\\" in relative or ".." in Path(relative).parts:
            raise TranslationUnsupported("media src must be a safe relative project path")
        key = (kind, relative)
        if key in self._asset_ids:
            return self._asset_ids[key]
        identifier = f"asset_{len(self.assets)}"
        self.assets.append(B.asset(identifier, relative, kind=kind))
        self._asset_ids[key] = identifier
        return identifier

    def _text_template(self, element: _Element, path: str) -> str:
        parts: list[str] = []
        for child in element.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, _ExprChild):
                expression = child.expression.strip()
                match = re.match(r"^props\.([A-Za-z_][A-Za-z0-9_]*)$", expression)
                if match:
                    name = match.group(1)
                    if name not in self.props:
                        raise TranslationUnsupported(f"text references unknown prop {name}")
                    if name not in self.props_specs:
                        self.props_specs[name] = _infer_prop(name, self.props[name])
                    parts.append("{" + name + "}")
                else:
                    raise TranslationUnsupported("dynamic text expression requires runtime")
            else:
                raise TranslationUnsupported("mixed nested JSX inside text element")
        return " ".join(part for part in parts if part).strip()

    def _style_opacity(self, style: dict[str, Any]) -> Any:
        if "opacity" not in style:
            return 1.0
        value = style["opacity"]
        if isinstance(value, dict) and value.get("kind") == "track":
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        raise TranslationUnsupported("opacity must be numeric or interpolate track")

    def _font_file(self, attrs: dict[str, _Attr]) -> str | None:
        if "fontFile" not in attrs:
            return None
        value = _attr_value(attrs, "fontFile", context=self.context)
        if not isinstance(value, str) or not value.strip():
            raise TranslationUnsupported("fontFile must be a static relative path")
        if value.startswith(("http://", "https://", "data:", "//")):
            raise TranslationUnsupported("fontFile must be a local project path")
        relative = value.lstrip("/")
        if "\\" in relative or ".." in Path(relative).parts:
            raise TranslationUnsupported("fontFile must be a safe relative path")
        return relative

    def _transform_from_style(
        self, style: dict[str, Any], *, box: dict[str, float]
    ) -> Any:
        opacity = self._style_opacity(style)
        channels: dict[str, Any] = {"opacity": opacity}
        if "transform" in style:
            origin_x, origin_y = _transform_origin(
                style.get("transformOrigin"), box, self.width, self.height
            )
            parsed = _css_transform(
                style.get("transform"),
                box=box,
                origin_x=origin_x,
                origin_y=origin_y,
                width=self.width,
                height=self.height,
            )
            if parsed is not None:
                channels.update(parsed)
        return B.transform(**channels)

    def _background_layers(
        self, style: dict[str, Any], path: str, element: _Element | None = None
    ) -> list[Any]:
        color = style.get("backgroundColor", style.get("background"))
        if color is None:
            return []
        if isinstance(color, str):
            if color.lower() in ("transparent", "none"):
                return []
        elif isinstance(color, dict) and color.get("kind") == "color_track":
            pass
        else:
            raise TranslationUnsupported("background color must be static or a color track")
        have_geometry = element is not None and any(
            key in style for key in ("left", "top", "width", "height")
        )
        box_values = (
            _attr_box(element.attrs, style, self.width, self.height)
            if have_geometry
            else {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
        )
        box = Box(**box_values)
        radius = 0.0
        if element is not None and "borderRadius" in style:
            radius_value = style["borderRadius"]
            if isinstance(radius_value, bool):
                raise TranslationUnsupported("borderRadius must be numeric")
            if isinstance(radius_value, (int, float)):
                radius = max(0.0, float(radius_value) / float(min(self.width, self.height)))
            elif isinstance(radius_value, str) and radius_value.endswith("%"):
                radius = max(0.0, float(radius_value[:-1]) / 100.0)
            elif isinstance(radius_value, str) and radius_value.endswith("px"):
                radius = max(
                    0.0, float(radius_value[:-2]) / float(min(self.width, self.height))
                )
            else:
                raise TranslationUnsupported("unsupported borderRadius")
        layer_id = self._new_id("background")
        transform = (
            self._transform_from_style(style, box=box_values)
            if element is not None
            else None
        )
        layer = B.rect(
            layer_id,
            box=box,
            radius=min(0.5, radius),
            fill=color,
            transform=transform,
        )
        return [self._record("div.backgroundColor", path + "/backgroundColor", layer)]

    def _media_options(
        self, tag: str, attrs: dict[str, _Attr]
    ) -> dict[str, Any]:
        fps_fraction = Fraction(str(self.fps))

        def numeric(name: str) -> float:
            return _expr_number(
                _attr_value(attrs, name, context=self.context), f"{tag} {name}"
            )

        rate = numeric("playbackRate") if "playbackRate" in attrs else 1.0
        if abs(rate - 1.0) > 1e-9:
            raise TranslationUnsupported(f"{tag} playbackRate != 1 requires runtime")
        start_frame: int | None = None
        for alias in ("trimBefore", "startFrom"):
            if alias in attrs:
                value = numeric(alias)
                if value < 0 or not float(value).is_integer():
                    raise TranslationUnsupported(
                        f"{tag} {alias} must be a non-negative integer frame"
                    )
                if start_frame is not None and start_frame != int(value):
                    raise TranslationUnsupported(f"{tag} trimBefore and startFrom disagree")
                start_frame = int(value)
        if start_frame is None:
            start_frame = 0
        end_frame: int | None = None
        for alias in ("trimAfter", "endAt"):
            if alias in attrs:
                value = numeric(alias)
                if value < 0 or not float(value).is_integer():
                    raise TranslationUnsupported(
                        f"{tag} {alias} must be a non-negative integer frame"
                    )
                if end_frame is not None and end_frame != int(value):
                    raise TranslationUnsupported(f"{tag} trimAfter and endAt disagree")
                end_frame = int(value)
        duration: int | None = None
        if "durationInFrames" in attrs:
            value = numeric("durationInFrames")
            if value <= 0 or not float(value).is_integer():
                raise TranslationUnsupported(
                    f"{tag} durationInFrames must be a positive integer"
                )
            duration = int(value)
        if end_frame is not None:
            if end_frame <= start_frame:
                raise TranslationUnsupported(f"{tag} trim range is empty")
            end_duration = end_frame - start_frame
            duration = end_duration if duration is None else min(duration, end_duration)
        volume = 1.0
        if "volume" in attrs:
            volume = _expr_number(
                _attr_value(attrs, "volume", context=self.context), f"{tag} volume"
            )
            if not 0 <= volume <= 4:
                raise TranslationUnsupported(f"{tag} volume must be within [0, 4]")
        muted = False
        if "muted" in attrs:
            muted_value = _attr_value(attrs, "muted", context=self.context)
            if not isinstance(muted_value, bool):
                raise TranslationUnsupported(f"{tag} muted must be boolean")
            muted = muted_value
        loop = False
        if "loop" in attrs:
            loop_value = _attr_value(attrs, "loop", context=self.context)
            if not isinstance(loop_value, bool):
                raise TranslationUnsupported(f"{tag} loop must be boolean")
            loop = loop_value
        if loop and tag == "Audio":
            raise TranslationUnsupported("Audio loop requires runtime")
        if loop and (
            start_frame != 0 or end_frame is not None or duration is not None
        ):
            raise TranslationUnsupported(
                "looped media with a trimmed range requires runtime"
            )
        return {
            "source_start": Fraction(start_frame, 1) / fps_fraction,
            "duration": duration,
            "volume": volume,
            "muted": muted,
            "loop": loop,
        }

    def translate_root(self, root: _Element) -> None:
        translated = self._translate(root, root.path or "root", separable=False, in_container=False)
        if isinstance(translated, list):
            self.layers.extend(translated)
        elif translated is not None:
            self.layers.append(translated)
        if self.body_issues:
            self.whole_required = True
            for issue in self.body_issues:
                self.unsupported.append(
                    {
                        "path": "component_body",
                        "tag": self.composition,
                        "extension": "runtime",
                        "reason": issue,
                        "separable": False,
                    }
                )
            self.extensions_seen.append("runtime-hooks")
            for item in self.live_subtrees:
                item["separable"] = False
                item["temporarily_live"] = True

    def _translate(
        self,
        element: _Element,
        path: str,
        *,
        separable: bool,
        in_container: bool,
    ) -> Any:
        tag = element.tag
        try:
            attrs = element.attrs
            if "...spread" in attrs:
                raise TranslationUnsupported("attribute spreads require runtime evaluation")
            if tag == "AbsoluteFill":
                style = _attr_style(attrs, context=self.context)
                if "transform" in style or "transformOrigin" in style:
                    raise TranslationUnsupported(
                        "transform on AbsoluteFill container requires group transform"
                    )
                children = self._translate_children(
                    element, path, separable=separable, in_container=in_container
                )
                layers = self._background_layers(style, path) + children
                if not layers:
                    return None
                if len(layers) == 1 and "fontFamily" not in style:
                    return layers[0]
                group_id = self._new_id("AbsoluteFill")
                if any(key in style for key in _LAYOUT_ONLY_STYLE_KEYS):
                    self.warnings.append(f"{path}: layout-only CSS keys are not translated")
                group = B.group(group_id, layers)
                self._record(tag, path, group)
                return group
            if tag == "Sequence":
                from_frame = _attr_integer(attrs, "from", 0, context=self.context)
                if "durationInFrames" in attrs:
                    duration = _attr_integer(
                        attrs, "durationInFrames", context=self.context
                    )
                    if duration <= 0:
                        raise TranslationUnsupported("Sequence durationInFrames must be positive")
                else:
                    duration = None
                trim_before = _attr_integer(
                    attrs, "trimBefore", 0, context=self.context
                )
                if trim_before < 0:
                    raise TranslationUnsupported("Sequence trimBefore cannot be negative")
                if "playbackRate" in attrs:
                    rate = _attr_number(attrs, "playbackRate", context=self.context)
                    if abs(rate - 1.0) > 1e-9:
                        raise TranslationUnsupported("Sequence playbackRate != 1 requires runtime")
                if "loop" in attrs:
                    loop_value = _attr_value(attrs, "loop", context=self.context)
                    if not isinstance(loop_value, bool):
                        raise TranslationUnsupported("Sequence loop must be boolean")
                    if loop_value:
                        raise TranslationUnsupported("Sequence loop requires runtime")
                freeze_frame = None
                if "freeze" in attrs:
                    freeze_frame = _attr_integer(attrs, "freeze", context=self.context)
                    if freeze_frame < 0:
                        raise TranslationUnsupported("Sequence freeze frame cannot be negative")
                offset = attrs.get("offset")
                if offset is not None:
                    raise TranslationUnsupported("Sequence layout offset requires runtime")
                children = self._translate_children(
                    element, path, separable=True, in_container=True
                )
                if freeze_frame is not None:
                    freeze_layer = B.freeze(
                        self._new_id("Freeze"), children, frame=freeze_frame
                    )
                    self._record("Sequence.freeze", path + "/freeze", freeze_layer)
                    children = [freeze_layer]
                sequence_id = self._new_id("Sequence")
                sequence = B.sequence(
                    sequence_id,
                    children,
                    from_frame=from_frame,
                    duration_in_frames=duration,
                    trim_start=trim_before,
                )
                self._record(tag, path, sequence)
                return sequence
            if tag == "Series":
                entries = []
                for index, child in enumerate(element.children):
                    if not isinstance(child, _Element) or child.tag not in ("Series.Sequence", "Sequence"):
                        raise TranslationUnsupported(
                            "Series children must be Series.Sequence elements"
                        )
                    duration = _attr_integer(
                        child.attrs, "durationInFrames", context=self.context
                    )
                    child_path = f"{path}/Series.Sequence[{index}]"
                    group_children = self._translate_children(
                        child, child_path, separable=True, in_container=True
                    )
                    group_id = self._new_id("SeriesItem")
                    item_layer = B.group(group_id, group_children)
                    self._record("Series.Sequence", child_path, item_layer)
                    entries.append(B.series_entry(item_layer, duration))
                series_id = self._new_id("Series")
                series = B.series(series_id, entries)
                self._record(tag, path, series)
                return series
            if tag == "Loop":
                duration = _attr_integer(attrs, "durationInFrames", context=self.context)
                times = (
                    _attr_integer(attrs, "times", context=self.context)
                    if "times" in attrs
                    else None
                )
                children = self._translate_children(
                    element, path, separable=True, in_container=True
                )
                loop_id = self._new_id("Loop")
                layer = B.loop(
                    loop_id,
                    children,
                    loop_duration_in_frames=duration,
                    times=times,
                )
                self._record(tag, path, layer)
                return layer
            if tag == "Freeze":
                frame = _attr_integer(attrs, "frame", context=self.context)
                if frame < 0:
                    raise TranslationUnsupported("Freeze frame cannot be negative")
                children = self._translate_children(
                    element, path, separable=True, in_container=True
                )
                freeze_id = self._new_id("Freeze")
                layer = B.freeze(freeze_id, children, frame=frame)
                self._record(tag, path, layer)
                return layer
            if tag == "Solid":
                color = _attr_value(attrs, "color", "#000000", context=self.context)
                if not isinstance(color, str):
                    raise TranslationUnsupported("Solid color must be a static color")
                layer = B.solid(self._new_id("Solid"), color=color)
                self._record(tag, path, layer)
                return layer
            if tag in ("Img", "Video", "Audio"):
                src = _attr_value(attrs, "src", context=self.context)
                if not isinstance(src, str):
                    raise TranslationUnsupported(f"{tag} src must be staticFile(...) or a path")
                style = _attr_style(attrs, context=self.context)
                kind = {"Img": "image", "Video": "video", "Audio": "audio"}[tag]
                asset_id = self._asset(src, kind)
                layer_id = self._new_id(tag)
                box_values = _attr_box(attrs, style, self.width, self.height)
                if tag == "Img":
                    if any(
                        key in attrs
                        for key in (
                            "trimBefore",
                            "startFrom",
                            "trimAfter",
                            "endAt",
                            "durationInFrames",
                            "playbackRate",
                            "volume",
                            "muted",
                            "loop",
                        )
                    ):
                        raise TranslationUnsupported("Img does not accept media trim props")
                    fit = style.get("objectFit", "contain")
                    if fit == "fill":
                        fit = "stretch"
                    if fit not in ("contain", "cover", "stretch"):
                        raise TranslationUnsupported("unsupported objectFit")
                    layer = B.image(
                        layer_id,
                        asset_id,
                        fit=fit,
                        box=B.box(**box_values),
                        transform=self._transform_from_style(style, box=box_values),
                    )
                elif tag == "Video":
                    media = self._media_options(tag, attrs)
                    fit = style.get("objectFit", "contain")
                    if fit == "fill":
                        fit = "stretch"
                    if fit not in ("contain", "cover", "stretch"):
                        raise TranslationUnsupported("unsupported objectFit")
                    layer = B.video(
                        layer_id,
                        asset_id,
                        fit=fit,
                        box=B.box(**box_values),
                        source_start=media["source_start"],
                        play_audio=not media["muted"],
                        volume=media["volume"],
                        loop=media["loop"],
                        duration_in_frames=media["duration"],
                        transform=self._transform_from_style(style, box=box_values),
                    )
                else:
                    media = self._media_options(tag, attrs)
                    layer = B.audio(
                        layer_id,
                        asset_id,
                        source_start=media["source_start"],
                        volume=0.0 if media["muted"] else media["volume"],
                        duration_in_frames=media["duration"],
                    )
                self._record(tag, path, layer)
                return layer
            if tag == "Chart":
                data = _attr_value(attrs, "data", context=self.context)
                if not isinstance(data, list):
                    raise TranslationUnsupported("Chart data must be a static literal array")
                points = []
                for entry in data:
                    if not isinstance(entry, dict) or not {"label", "value"} <= set(entry):
                        raise TranslationUnsupported("Chart data items require label and value")
                    points.append(
                        B.chart_point(
                            str(entry["label"]),
                            entry["value"],
                            entry.get("color"),
                        )
                    )
                style = _attr_style(attrs, context=self.context)
                chart_kind = _attr_value(attrs, "chart", "bar", context=self.context)
                if chart_kind not in ("bar", "line", "area", "pie"):
                    raise TranslationUnsupported("unsupported chart kind")
                box_values = _attr_box(attrs, style, self.width, self.height)
                font_file = self._font_file(attrs)
                layer = B.chart(
                    self._new_id("Chart"),
                    chart=chart_kind,
                    data=points,
                    box=B.box(**box_values),
                    title=str(_attr_value(attrs, "title", "", context=self.context)),
                    show_values=bool(
                        _attr_value(attrs, "showValues", False, context=self.context)
                    ),
                    progress=_attr_value(attrs, "progress", 1.0, context=self.context),
                    font_family=str(style.get("fontFamily", "Arial")),
                    font_file=font_file,
                    transform=self._transform_from_style(style, box=box_values),
                )
                self._record(tag, path, layer)
                return layer
            if tag in ("div", "span", "p", "h1", "h2", "h3", "h4", "h5", "h6") or tag == "Fragment":
                style = _attr_style(attrs, context=self.context)
                if any(key in style for key in _LAYOUT_ONLY_STYLE_KEYS):
                    self.warnings.append(f"{path}: layout-only CSS keys are ignored")
                element_children = [child for child in element.children if isinstance(child, _Element)]
                if element_children:
                    if any(
                        key in style
                        for key in ("transform", "transformOrigin", "opacity")
                    ):
                        raise TranslationUnsupported(
                            "group transform or opacity on container requires browser DOM grouping"
                        )
                    if tag != "Fragment" and any(
                        key in style
                        for key in (
                            "left",
                            "top",
                            "width",
                            "height",
                            "backgroundColor",
                            "background",
                        )
                    ):
                        raise TranslationUnsupported(
                            "positioned container layout requires browser DOM layout"
                        )
                    children = self._translate_children(
                        element,
                        path,
                        separable=separable,
                        in_container=in_container,
                    )
                    if not children:
                        return None
                    if len(children) == 1:
                        return children[0]
                    group_id = self._new_id(tag)
                    group = B.group(group_id, children)
                    self._record(tag, path, group)
                    return group
                text_value = self._text_template(element, path)
                background = self._background_layers(style, path, element)
                if tag != "div" and not isinstance(element, _Element):
                    raise TranslationUnsupported("unsupported text element")
                if tag == "div" and background and text_value:
                    text_layer = self._text_layer(
                        element, path + "/text", style, text_value, box_override=None
                    )
                    group_id = self._new_id("div")
                    group = B.group(group_id, background + [text_layer])
                    self._record(tag, path, group)
                    return group
                if text_value:
                    layer = self._text_layer(
                        element,
                        path,
                        style,
                        text_value,
                        box_override=None,
                    )
                    if background and tag == "div":
                        layer = B.group(self._new_id("div"), background + [layer])
                    return layer
                if background:
                    return background[0] if len(background) == 1 else B.group(
                        self._new_id("div"), background
                    )
                if not text_value:
                    raise TranslationUnsupported("empty JSX element has no native layer")
                raise TranslationUnsupported("empty element")
            raise TranslationUnsupported(f"unsupported JSX component <{tag}>")
        except TranslationUnsupported as exc:
            extension = exc.extension or _extension_for_tag(tag)
            self._unsupported(element, path, str(exc), separable=separable or in_container)
            if extension and extension not in self.extensions_seen and extension not in (
                "charts",
                "shapes-paths",
            ):
                self.extensions_seen.append(extension)
            return None

    def _translate_children(
        self,
        element: _Element,
        path: str,
        *,
        separable: bool,
        in_container: bool,
    ) -> list[Any]:
        layers: list[Any] = []
        for index, child in enumerate(element.children):
            if isinstance(child, str):
                child_text = child.strip()
                if child_text:
                    # Bare text inside a structural container becomes a text layer.
                    text_el = _Element("div", {}, [child], path=f"{path}/text[{index}]")
                    result = self._translate(
                        text_el,
                        f"{path}/text[{index}]",
                        separable=separable,
                        in_container=in_container,
                    )
                    if result is not None:
                        layers.append(result)
                continue
            if isinstance(child, _ExprChild):
                expr_path = f"{path}/expression[{index}]"
                entry = {
                    "path": expr_path,
                    "tag": "expression",
                    "extension": "runtime",
                    "reason": "dynamic child expression requires runtime evaluation",
                    "separable": separable,
                }
                self.unsupported.append(entry)
                if separable:
                    self.live_subtrees.append(
                        {
                            **entry,
                            "execution_mode": "managed",
                            "fallback": "frozen",
                            "editable_fields": ["placement"],
                            "timing": {"start_frame": 0, "parent": path},
                        }
                    )
                else:
                    self.whole_required = True
                continue
            child_path = f"{path}/{child.tag}[{index}]"
            child.path = child_path
            result = self._translate(
                child,
                child_path,
                separable=separable,
                in_container=in_container or element.tag in (
                    "Sequence",
                    "Series",
                    "Series.Sequence",
                    "Loop",
                    "Freeze",
                ),
            )
            if isinstance(result, list):
                layers.extend(result)
            elif result is not None:
                layers.append(result)
        return layers

    def _text_layer(
        self,
        element: _Element,
        path: str,
        style: dict[str, Any],
        text_value: str,
        *,
        box_override: dict[str, float] | None,
    ) -> Any:
        unit = min(self.width, self.height)
        font_size = style.get("fontSize", unit * 0.08)
        if isinstance(font_size, str) and font_size.strip().endswith("px"):
            try:
                font_size = float(font_size.strip()[:-2])
            except ValueError as exc:
                raise TranslationUnsupported("fontSize must be numeric") from exc
        if isinstance(font_size, bool) or not isinstance(font_size, (int, float)):
            raise TranslationUnsupported("fontSize must be numeric")
        size = float(font_size) / unit
        color = style.get("color", "#FFFFFF")
        if not isinstance(color, str):
            raise TranslationUnsupported("text color must be static")
        weight_value = style.get("fontWeight", 400)
        if weight_value == "bold":
            weight = 700
        elif weight_value == "normal":
            weight = 400
        elif isinstance(weight_value, (int, float)) and not isinstance(weight_value, bool):
            weight = int(weight_value)
        else:
            raise TranslationUnsupported("unsupported fontWeight")
        align = style.get("textAlign", "left")
        if align not in ("left", "center", "right"):
            raise TranslationUnsupported("unsupported textAlign")
        letter_spacing_value = style.get("letterSpacing", 0.0)
        if isinstance(letter_spacing_value, str) and letter_spacing_value.endswith("px"):
            letter_spacing = float(letter_spacing_value[:-2]) / max(1.0, float(font_size))
        elif isinstance(letter_spacing_value, (int, float)) and not isinstance(letter_spacing_value, bool):
            letter_spacing = float(letter_spacing_value)
        else:
            raise TranslationUnsupported("unsupported letterSpacing")
        box_values = _attr_box(element.attrs, style, self.width, self.height)
        layer = B.text(
            self._new_id("Text"),
            text_value,
            box=B.box(**box_values),
            font_family=str(style.get("fontFamily", "Arial")),
            font_file=self._font_file(element.attrs),
            size=max(0.001, min(1.0, size)),
            weight=max(1, min(1000, weight)),
            italic=style.get("fontStyle") == "italic",
            line_height=float(style.get("lineHeight", 1.2)),
            letter_spacing=max(-0.5, min(2.0, letter_spacing)),
            color=color,
            align=align,
            valign="top",
            transform=self._transform_from_style(style, box=box_values),
        )
        self._record(element.tag, path, layer)
        return layer


def _frozen_plan(
    *,
    composition: str,
    source_fingerprint: str,
    width: int,
    height: int,
    fps: int | float | str,
    duration_in_frames: int,
    required: bool,
    reason: str | None,
    alpha: bool = True,
    has_audio: bool = False,
) -> dict[str, Any]:
    return {
        "required": required,
        "reason": reason,
        "composition": composition,
        "source_fingerprint": source_fingerprint,
        "remotion_version": REMOTION_VERSION,
        "timing": {
            "width": width,
            "height": height,
            "fps": str(Fraction(str(fps))),
            "duration_in_frames": duration_in_frames,
        },
        "alpha": alpha,
        "audio": has_audio,
        "editable_fields": ["placement"],
        "playback_only": True,
        "note": "Create frozen fallback with an explicit managed render or supplied media; stale detection uses source_fingerprint.",
    }


def translate_tsx(
    source: str,
    *,
    composition: str | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int | float | str = 30,
    duration_in_frames: int = 90,
    props: dict[str, Any] | None = None,
    source_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Translate a static TSX subset into a native scene and conversion report."""
    if width <= 0 or height <= 0 or duration_in_frames <= 0:
        raise TranslationError("Translation dimensions and duration must be positive")
    fingerprint = source_fingerprint or __import__("hashlib").sha256(source.encode("utf8")).hexdigest()
    composition_name = composition or "Composition"
    base_report = {
        "schema_version": 1,
        "composition": composition_name,
        "source_fingerprint": fingerprint,
        "width": width,
        "height": height,
        "fps": str(Fraction(str(fps))),
        "duration_in_frames": duration_in_frames,
        "props": dict(props or {}),
        "translated": [],
        "unsupported": [],
        "live_subtrees": [],
        "warnings": [],
        "extensions": [],
        "status": "unparsed",
        "execution_mode": "frozen_fallback",
        "runtime_required": True,
        "whole_composition_runtime_required": True,
        "native_scene": None,
        "report": {},
        "frozen_plan": _frozen_plan(
            composition=composition_name,
            source_fingerprint=fingerprint,
            width=width,
            height=height,
            fps=fps,
            duration_in_frames=duration_in_frames,
            required=True,
            reason="source could not be statically parsed",
        ),
    }
    try:
        prefix, jsx_source = _find_component_jsx(source, composition)
        body_issues = _component_body_issues(prefix)
        root, end = _parse_jsx_element(jsx_source, 0)
        remainder = jsx_source[end:].strip()
        if remainder and not remainder.startswith((";", ")", "}", ",")):
            raise TranslationError("Unexpected trailing tokens after JSX root")
    except TranslationUnsupported as exc:
        base_report["unsupported"] = [
            {"path": "root", "tag": composition_name, "extension": "runtime", "reason": str(exc), "separable": False}
        ]
        base_report["report"] = {
            "summary": "source could not be statically translated",
            "reason": str(exc),
            "editable_fields": [],
        }
        return base_report
    except TranslationError as exc:
        base_report["report"] = {
            "summary": "source could not be statically parsed",
            "reason": str(exc),
            "editable_fields": [],
        }
        return base_report
    translator = _Translator(
        composition=composition_name,
        width=width,
        height=height,
        fps=fps,
        duration_in_frames=duration_in_frames,
        props=props,
        source_fingerprint=fingerprint,
    )
    translator.body_issues = body_issues
    translator.translate_root(root)

    native_scene_dict = None
    scene_errors: list[str] = []
    if not translator.whole_required and not body_issues:
        try:
            scene = B.scene(
                f"translated_{re.sub(r'[^A-Za-z0-9_.-]+', '_', composition_name)}",
                title=f"Translated {composition_name}",
                width=width,
                height=height,
                fps=fps,
                duration_in_frames=duration_in_frames,
                props=translator.props_specs,
                assets=translator.assets,
                layers=translator.layers,
            )
            native_scene_dict = json.loads(canonical_scene_json(scene))
        except Exception as exc:
            scene_errors.append(str(exc))
            translator.whole_required = True
    unsupported = list(translator.unsupported)
    if body_issues and not any(item["path"] == "component_body" for item in unsupported):
        for issue in body_issues:
            unsupported.append(
                {
                    "path": "component_body",
                    "tag": composition_name,
                    "extension": "runtime-hooks",
                    "reason": issue,
                    "separable": False,
                }
            )
    for issue in scene_errors:
        translator.warnings.append(f"native scene validation failed: {issue}")
    live = translator.live_subtrees
    if translator.whole_required or body_issues:
        execution_mode = "frozen_fallback"
        status = "runtime_required"
        native_scene_dict = None
        for item in live:
            item["separable"] = False
    elif live or unsupported:
        execution_mode = "native_with_live_subtrees"
        status = "partial"
    else:
        execution_mode = "native"
        status = "translated"
    runtime_required = bool(unsupported or live or translator.whole_required or body_issues)
    extensions = []
    for identifier in translator.extensions_seen:
        try:
            extensions.append(extension_boundary(identifier))
        except RemotionError:
            extensions.append(
                {
                    "id": "runtime-hooks",
                    "title": "Arbitrary hooks / runtime",
                    "execution_mode": "managed",
                    "native_equivalent": None,
                    "editable_fields": [],
                    "fallback": "frozen",
                    "known_differences": "Arbitrary hooks and DOM access require the original runtime.",
                }
            )
    reason = None
    if translator.whole_required or body_issues:
        reason = "; ".join(sorted({item["reason"] for item in unsupported})) or "runtime-required subtree"
    elif live:
        reason = "separable runtime-dependent subtrees remain live"
    report = {
        "summary": {
            "native": status,
            "translated_layers": len(translator.translated),
            "unsupported_count": len(unsupported),
            "live_subtrees": len(live),
            "runtime_required": runtime_required,
            "whole_composition_runtime_required": bool(translator.whole_required or body_issues),
        },
        "translated": translator.translated,
        "unsupported": unsupported,
        "live_subtrees": live,
        "warnings": translator.warnings,
        "editable_fields": sorted(
            {field for item in translator.translated for field in item["editable_fields"]}
        ),
        "execution_boundary": {
            "native_layers": bool(native_scene_dict),
            "live_subtrees": len(live),
            "frozen_fallback_required": runtime_required,
            "extensions": extensions,
        },
        "provenance": {
            "source_fingerprint": fingerprint,
            "remotion_version": REMOTION_VERSION,
            "translation": "static-jsx-subset",
        },
    }
    boundary_summary = {
        "execution_mode": execution_mode,
        "runtime_required": runtime_required,
        "whole_composition_runtime_required": bool(
            translator.whole_required or body_issues
        ),
        "unsupported": [
            {
                "path": item["path"],
                "tag": item["tag"],
                "extension": item["extension"],
                "reason": item["reason"],
                "separable": item["separable"],
            }
            for item in unsupported
        ],
        "live_subtrees": [
            {
                "path": item["path"],
                "execution_mode": item["execution_mode"],
                "fallback": item["fallback"],
            }
            for item in live
        ],
    }
    report["translation_boundaries"] = boundary_summary
    return {
        **base_report,
        "status": status,
        "execution_mode": execution_mode,
        "runtime_required": runtime_required,
        "whole_composition_runtime_required": bool(translator.whole_required or body_issues),
        "native_scene": native_scene_dict,
        "translated": translator.translated,
        "unsupported": unsupported,
        "live_subtrees": live,
        "warnings": translator.warnings,
        "extensions": extensions,
        "translation_boundaries": boundary_summary,
        "report": report,
        "frozen_plan": _frozen_plan(
            composition=composition_name,
            source_fingerprint=fingerprint,
            width=width,
            height=height,
            fps=fps,
            duration_in_frames=duration_in_frames,
            required=runtime_required,
            reason=reason,
        ),
    }


def translate_project(
    directory: Path | str,
    entry: str = "index.tsx",
    *,
    composition: str | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int | float | str = 30,
    duration_in_frames: int = 90,
    props: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read a trusted-source TSX file passively and return its conversion report."""
    root = Path(directory).resolve(strict=True)
    path = _safe_entry(root, entry)
    source = path.read_text(encoding="utf8", errors="replace")
    fingerprint = project_fingerprint(root, entry)
    resolved_props = dict(props or {})
    if props is None:
        for name in ("input-props.json", "props.json"):
            candidate = root / name
            if candidate.is_file():
                loaded = json.loads(candidate.read_text(encoding="utf8"), parse_constant=_reject_json_constant)
                if isinstance(loaded, dict):
                    resolved_props = loaded
                break
    result = translate_tsx(
        source,
        composition=composition or re.sub(r"\.[^.]+$", "", path.name),
        width=width,
        height=height,
        fps=fps,
        duration_in_frames=duration_in_frames,
        props=resolved_props,
        source_fingerprint=fingerprint,
    )
    result["project"] = str(root)
    result["entry"] = entry
    result["originals_modified"] = False
    result["originals"] = {
        "entry_sha256": __import__("hashlib").sha256(path.read_bytes()).hexdigest(),
        "lockfiles": [
            name
            for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
            if (root / name).is_file()
        ],
    }
    return result


__all__ = [
    "EXTENSION_BOUNDARIES",
    "FrozenMetadata",
    "TranslationError",
    "TranslationUnsupported",
    "create_frozen_fallback",
    "extension_boundary",
    "extension_report",
    "frozen_playback_plan",
    "frozen_status",
    "list_frozen",
    "load_frozen_artifact",
    "rebake_frozen",
    "translate_project",
    "translate_tsx",
]
