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


def _eval_expr(expr: str, props: dict[str, Any] | None = None) -> Any:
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
    if text.startswith("staticFile("):
        inner, end = _balanced(text, len("staticFile"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("staticFile expression is not standalone")
        value = _eval_expr(inner, props)
        if not isinstance(value, str):
            raise TranslationUnsupported("staticFile requires a string path")
        return value
    if text.startswith("interpolate("):
        inner, end = _balanced(text, len("interpolate"), "(", ")")
        if end != len(text):
            raise TranslationUnsupported("interpolate expression is not standalone")
        args = _split_top_level(inner)
        if len(args) < 3 or len(args) > 4:
            raise TranslationUnsupported("interpolate requires frame, input range and output range")
        if args[0].strip() != "frame":
            raise TranslationUnsupported("interpolate must use the component frame")
        inputs = _eval_expr(args[1], props)
        outputs = _eval_expr(args[2], props)
        if (
            not isinstance(inputs, list)
            or not isinstance(outputs, list)
            or len(inputs) != len(outputs)
            or len(inputs) < 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in inputs + outputs)
        ):
            raise TranslationUnsupported("interpolate ranges must be numeric arrays")
        if any(a >= b for a, b in zip(inputs, inputs[1:], strict=False)):
            raise TranslationUnsupported("interpolate input range must increase")
        extrapolate = "clamp"
        if len(args) == 4:
            options = _eval_expr(args[3], props)
            if not isinstance(options, dict):
                raise TranslationUnsupported("interpolate options must be a literal object")
            if options.get("easing") is not None:
                raise TranslationUnsupported("interpolate easing options require runtime")
            left = options.get("extrapolateLeft", "extend")
            right = options.get("extrapolateRight", "extend")
            if left == "identity" or right == "identity" or "extrapolate" in options:
                raise TranslationUnsupported("interpolate extrapolation option is not translated")
            if left not in ("clamp", "extend") or right not in ("clamp", "extend"):
                raise TranslationUnsupported("unsupported interpolate extrapolation")
            extrapolate = "clamp" if left == "clamp" and right == "clamp" else "linear"
        return {
            "kind": "track",
            "keys": [
                {"at": float(at), "value": float(value), "ease": "linear"}
                for at, value in zip(inputs, outputs, strict=True)
            ],
            "extrapolate": extrapolate,
        }
    if text.startswith("interpolateColors("):
        raise TranslationUnsupported("interpolateColors expressions require explicit native color track edits")
    if text.startswith("spring(") or text.startswith("Easing."):
        raise TranslationUnsupported("spring/Easing expressions require explicit native easing edits")
    if text.startswith("["):
        inner, end = _balanced(text, 0, "[", "]")
        if end != len(text):
            raise TranslationUnsupported("array expression is not standalone")
        return [_eval_expr(item, props) for item in _split_top_level(inner)]
    if text.startswith("{"):
        inner, end = _balanced(text, 0, "{", "}")
        if end != len(text):
            raise TranslationUnsupported("object expression is not standalone")
        result: dict[str, Any] = {}
        for entry in _split_top_level(inner):
            key_text, value_text = _split_object_entry(entry)
            if key_text.startswith(("'", '"')):
                key = _parse_string_literal(key_text)
            elif re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", key_text):
                key = key_text
            else:
                raise TranslationUnsupported(f"unsupported object key: {key_text}")
            result[key] = _eval_expr(value_text, props)
        return result
    if text[0] in ("'", '"', "`"):
        if len(text) >= 2 and text[-1] == text[0]:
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


def _attr_value(attrs: dict[str, _Attr], name: str, default: Any = None) -> Any:
    if name not in attrs:
        return default
    attr = attrs[name]
    if attr.kind == "string":
        return attr.value
    if attr.kind == "bool":
        return bool(attr.value)
    return _eval_expr(attr.value)


def _attr_number(attrs: dict[str, _Attr], name: str, default: float | None = None) -> float:
    value = _attr_value(attrs, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if value is None and default is not None:
            return float(default)
        raise TranslationUnsupported(f"attribute {name} must be numeric")
    return value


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
}
_LAYOUT_ONLY_STYLE_KEYS = {"padding", "display", "position", "overflow"}


def _attr_style(attrs: dict[str, _Attr]) -> dict[str, Any]:
    if "style" not in attrs:
        return {}
    value = _attr_value(attrs, "style")
    if not isinstance(value, dict):
        raise TranslationUnsupported("style attribute must be a literal object")
    for key in value:
        if key not in _SUPPORTED_STYLE_KEYS:
            raise TranslationUnsupported(f"unsupported style property: {key}")
    return value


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

    def _transform_from_style(self, style: dict[str, Any]) -> Any:
        opacity = self._style_opacity(style)
        return B.transform(opacity=opacity)

    def _background_layers(
        self, style: dict[str, Any], path: str, element: _Element | None = None
    ) -> list[Any]:
        color = style.get("backgroundColor", style.get("background"))
        if color is None:
            return []
        if not isinstance(color, str):
            raise TranslationUnsupported("background color must be a static color")
        if color.lower() in ("transparent", "none"):
            return []
        have_geometry = element is not None and any(
            key in style for key in ("left", "top", "width", "height")
        )
        box = (
            Box(**_attr_box(element.attrs, style, self.width, self.height))
            if have_geometry
            else Box()
        )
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
        transform = self._transform_from_style(style) if element is not None else None
        layer = B.rect(
            layer_id,
            box=box,
            radius=min(0.5, radius),
            fill=color,
            transform=transform,
        )
        return [self._record("div.backgroundColor", path + "/backgroundColor", layer)]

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
                style = _attr_style(attrs)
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
                from_frame = int(_attr_number(attrs, "from", 0))
                if "durationInFrames" in attrs:
                    duration = int(_attr_number(attrs, "durationInFrames"))
                    if duration <= 0:
                        raise TranslationUnsupported("Sequence durationInFrames must be positive")
                else:
                    duration = None
                offset = attrs.get("offset")
                if offset is not None:
                    raise TranslationUnsupported("Sequence layout offset requires runtime")
                children = self._translate_children(
                    element, path, separable=True, in_container=True
                )
                sequence_id = self._new_id("Sequence")
                sequence = B.sequence(
                    sequence_id,
                    children,
                    from_frame=from_frame,
                    duration_in_frames=duration,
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
                    duration = int(_attr_number(child.attrs, "durationInFrames"))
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
                duration = int(_attr_number(attrs, "durationInFrames"))
                times = int(_attr_number(attrs, "times")) if "times" in attrs else None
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
                frame = int(_attr_number(attrs, "frame"))
                children = self._translate_children(
                    element, path, separable=True, in_container=True
                )
                freeze_id = self._new_id("Freeze")
                layer = B.freeze(freeze_id, children, frame=frame)
                self._record(tag, path, layer)
                return layer
            if tag == "Solid":
                color = _attr_value(attrs, "color", "#000000")
                if not isinstance(color, str):
                    raise TranslationUnsupported("Solid color must be a static color")
                layer = B.solid(self._new_id("Solid"), color=color)
                self._record(tag, path, layer)
                return layer
            if tag in ("Img", "Video", "Audio"):
                src = _attr_value(attrs, "src")
                if not isinstance(src, str):
                    raise TranslationUnsupported(f"{tag} src must be staticFile(...) or a path")
                style = _attr_style(attrs)
                kind = {"Img": "image", "Video": "video", "Audio": "audio"}[tag]
                asset_id = self._asset(src, kind)
                layer_id = self._new_id(tag)
                if tag == "Img":
                    fit = style.get("objectFit", "contain")
                    if fit == "fill":
                        fit = "stretch"
                    if fit not in ("contain", "cover", "stretch"):
                        raise TranslationUnsupported("unsupported objectFit")
                    layer = B.image(
                        layer_id,
                        asset_id,
                        fit=fit,
                        box=B.box(**_attr_box(attrs, style, self.width, self.height)),
                        transform=self._transform_from_style(style),
                    )
                elif tag == "Video":
                    fit = style.get("objectFit", "contain")
                    if fit == "fill":
                        fit = "stretch"
                    if fit not in ("contain", "cover", "stretch"):
                        raise TranslationUnsupported("unsupported objectFit")
                    layer = B.video(
                        layer_id,
                        asset_id,
                        fit=fit,
                        box=B.box(**_attr_box(attrs, style, self.width, self.height)),
                        transform=self._transform_from_style(style),
                    )
                else:
                    layer = B.audio(layer_id, asset_id)
                self._record(tag, path, layer)
                return layer
            if tag == "Chart":
                data = _attr_value(attrs, "data")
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
                style = _attr_style(attrs)
                chart_kind = _attr_value(attrs, "chart", "bar")
                if chart_kind not in ("bar", "line", "area", "pie"):
                    raise TranslationUnsupported("unsupported chart kind")
                layer = B.chart(
                    self._new_id("Chart"),
                    chart=chart_kind,
                    data=points,
                    box=B.box(**_attr_box(attrs, style, self.width, self.height)),
                    title=str(_attr_value(attrs, "title", "")),
                    show_values=bool(_attr_value(attrs, "showValues", False)),
                    progress=_attr_value(attrs, "progress", 1.0),
                )
                self._record(tag, path, layer)
                return layer
            if tag in ("div", "span", "p", "h1", "h2", "h3", "h4", "h5", "h6") or tag == "Fragment":
                style = _attr_style(attrs)
                if any(key in style for key in _LAYOUT_ONLY_STYLE_KEYS):
                    self.warnings.append(f"{path}: layout-only CSS keys are ignored")
                element_children = [child for child in element.children if isinstance(child, _Element)]
                if element_children:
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
            size=max(0.001, min(1.0, size)),
            weight=max(1, min(1000, weight)),
            italic=style.get("fontStyle") == "italic",
            line_height=float(style.get("lineHeight", 1.2)),
            letter_spacing=max(-0.5, min(2.0, letter_spacing)),
            color=color,
            align=align,
            valign="top",
            transform=self._transform_from_style(style),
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
