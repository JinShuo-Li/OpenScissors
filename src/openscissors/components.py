"""Typed component packages, selection resolution and field ownership."""

import hashlib
import importlib.util
import json
import re
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, JsonValue, model_validator

from .edit import ComponentEdit, Operation, _apply_batch, _change
from .model import (
    ComponentInstance,
    ComponentSelection,
    OwnedField,
    Project,
    Sequence,
    Track,
)
from .observations import resolve_observations
from .timing import FrameRange, Record

BUNDLED_PACKAGES = Path(__file__).with_name("packages")


class Manifest(Record):
    """Declarative package metadata. Reading this never executes package code."""

    id: str = Field(pattern=r"^[a-z0-9_][a-z0-9_.-]*$")
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+([-.+][A-Za-z0-9.-]+)?$")
    title: str = ""
    summary: str = ""
    intents: tuple[str, ...] = ()
    selection: tuple[str, ...] = ()
    builder: str | None = None
    params: str = "params.py"
    providers: tuple[str, ...] = ()
    presets: tuple[str, ...] = ()
    project_versions: tuple[int, ...] = (1,)
    outputs: tuple[str, ...] = ()
    tokens: dict[str, JsonValue] = {}
    cost: dict[str, JsonValue] = {}
    skill: str = "SKILL.md"


@dataclass(frozen=True)
class RegistryEntry:
    manifest: Manifest
    directory: Path
    source: str


@dataclass(frozen=True)
class ComponentPlan:
    project: Project
    report: dict
    proposal: "Proposal | None" = None
    manifest: Manifest | None = None
    params: dict = field(default_factory=dict)
    tokens: dict = field(default_factory=dict)
    instance: ComponentInstance | None = None


def _canon(value: Any) -> JsonValue:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _json_equal(left: Any, right: Any) -> bool:
    return _canon(left) == _canon(right)


def _safe_file(base: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError("Package file path must not be empty")
    candidate = (base / relative).resolve()
    if not candidate.is_relative_to(base.resolve()):
        raise ValueError("Package file must stay inside its directory")
    return candidate


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML in {path.name}: {exc}") from exc


def inspect_package(directory: Path | str) -> Manifest:
    """Read and validate component.toml without loading params or builder code."""
    base = Path(directory).resolve()
    manifest_path = base / "component.toml"
    if not manifest_path.is_file():
        raise ValueError(f"Missing component.toml in {base}")
    try:
        return Manifest.model_validate(_load_toml(manifest_path))
    except ValueError as exc:
        raise ValueError(f"Invalid component manifest {manifest_path}: {exc}") from exc


class Registry:
    """Bundled packages plus local project directories discovered as data."""

    def __init__(
        self,
        root: Path | str | None = None,
        search_paths: tuple[Path | str, ...] | list[Path | str] = (),
    ):
        self.root = Path(root).resolve() if root is not None else None
        self.search_paths = [Path(path).resolve() for path in search_paths]
        self._entries: dict[str, RegistryEntry] | None = None

    def _directories(self) -> list[tuple[Path, str]]:
        dirs: list[tuple[Path, str]] = [(BUNDLED_PACKAGES, "bundled")]
        if self.root is not None:
            dirs.append((self.root / ".osc" / "components", "local"))
        dirs.extend((path, "local") for path in self.search_paths)
        return dirs

    _bundled_cache: dict[Path, dict[str, RegistryEntry]] = {}

    def _scan_directory(self, directory: Path, source: str) -> dict[str, RegistryEntry]:
        entries: dict[str, RegistryEntry] = {}
        seen: set[str] = set()
        for manifest_path in sorted(directory.rglob("component.toml")):
            manifest = inspect_package(manifest_path.parent)
            if manifest.id in seen:
                raise ValueError(f"Duplicate component ID in {directory}: {manifest.id}")
            seen.add(manifest.id)
            entries[manifest.id] = RegistryEntry(
                manifest=manifest,
                directory=manifest_path.parent.resolve(),
                source=source,
            )
        return entries

    def _scan(self) -> dict[str, RegistryEntry]:
        entries: dict[str, RegistryEntry] = {}
        for directory, source in self._directories():
            if not directory.is_dir():
                continue
            if source == "bundled":
                key = directory.resolve()
                scanned = self._bundled_cache.get(key)
                if scanned is None:
                    scanned = self._scan_directory(directory, source)
                    self._bundled_cache[key] = scanned
                entries.update(scanned)
                continue
            entries.update(self._scan_directory(directory, source))
        return entries

    def entries(self) -> dict[str, RegistryEntry]:
        if self._entries is None:
            self._entries = self._scan()
        return self._entries

    def entry(self, component_id: str) -> RegistryEntry:
        entries = self.entries()
        if component_id not in entries:
            raise ValueError(f"Unknown component: {component_id}")
        return entries[component_id]

    def manifest(self, component_id: str) -> Manifest:
        return self.entry(component_id).manifest

    def manifests(self) -> list[Manifest]:
        return [entry.manifest for _, entry in sorted(self.entries().items())]

    def load_preset_data(self, component_id: str, preset: str) -> dict:
        if not preset:
            return {
                "params": {},
                "tokens": {},
                "description": "",
                "operations": [],
                "generated": [],
                "tasks": [],
                "affected": [],
                "hints": [],
                "metadata": {},
            }
        entry = self.entry(component_id)
        manifest = entry.manifest
        if preset not in manifest.presets:
            raise ValueError(f"Unknown preset {preset} for component {manifest.id}")
        directory = entry.directory / "presets"
        candidates = [directory / f"{preset}.json", directory / f"{preset}.toml"]
        path = next((item for item in candidates if item.is_file()), None)
        if path is None:
            raise ValueError(
                f"Component {manifest.id} declares preset {preset} but its file is missing"
            )
        _safe_file(entry.directory, str(path.relative_to(entry.directory)))
        if path.suffix == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid preset JSON for {manifest.id}: {exc}") from exc
        else:
            data = _load_toml(path)
        if not isinstance(data, dict):
            raise ValueError(f"Preset {preset} for {manifest.id} must be an object")
        wrapper = any(
            key in data
            for key in ("params", "tokens", "operations", "description", "version")
        )
        if not wrapper:
            data = {"params": data}
        raw = _canon(data)
        return {
            "params": raw.get("params") or {},
            "tokens": flatten_tokens(raw.get("tokens") or {}),
            "description": str(raw.get("description") or ""),
            "operations": raw.get("operations") or [],
            "generated": raw.get("generated") or [],
            "tasks": raw.get("tasks") or [],
            "affected": raw.get("affected") or [],
            "hints": raw.get("hints") or [],
            "metadata": raw.get("metadata") or {},
            "version": raw.get("version"),
        }

    def raw_preset_data(self, component_id: str, preset: str) -> dict:
        entry = self.entry(component_id)
        directory = entry.directory / "presets"
        for name, suffix in ((preset, ".json"), (preset, ".toml")):
            path = directory / f"{name}{suffix}"
            if path.is_file():
                _safe_file(entry.directory, str(path.relative_to(entry.directory)))
                return (
                    json.loads(path.read_text(encoding="utf8"))
                    if suffix == ".json"
                    else _load_toml(path)
                )
        raise ValueError(
            f"Component {entry.manifest.id} declares preset {preset} but its file is missing"
        )

    def load_params_class(self, component_id: str) -> type[BaseModel]:
        entry = self.entry(component_id)
        path = _safe_file(entry.directory, entry.manifest.params)
        module = _load_module(path, "params")
        cls = getattr(module, "Params", None)
        if not isinstance(cls, type) or not issubclass(cls, BaseModel):
            raise ValueError(
                f"Component {component_id} params module must define a Params model"
            )
        return cls

    def load_builder(self, component_id: str) -> Callable:
        entry = self.entry(component_id)
        if not entry.manifest.builder:
            raise ValueError(f"Component {component_id} is static and has no builder")
        path = _safe_file(entry.directory, entry.manifest.builder)
        module = _load_module(path, "build")
        builder = getattr(module, "build", None)
        if not callable(builder):
            raise ValueError(
                f"Component {component_id} builder module must define build(context)"
            )
        return builder

    def examples(self, component_id: str) -> dict[str, JsonValue]:
        entry = self.entry(component_id)
        directory = entry.directory / "examples"
        if not directory.is_dir():
            return {}
        result: dict[str, JsonValue] = {}
        for path in sorted(directory.glob("*.json")):
            _safe_file(entry.directory, str(path.relative_to(entry.directory)))
            try:
                result[path.stem] = _canon(json.loads(path.read_text(encoding="utf8")))
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid example JSON in {component_id}: {exc}"
                ) from exc
        return result

    def skill(self, component_id: str) -> str:
        entry = self.entry(component_id)
        path = _safe_file(entry.directory, entry.manifest.skill)
        return path.read_text(encoding="utf8") if path.is_file() else ""

    def describe(
        self, component_id: str, include: list[str] | tuple[str, ...] | None = None
    ) -> dict:
        entry = self.entry(component_id)
        manifest = entry.manifest
        wanted = (
            {"schema", "presets", "examples", "skill", "cost"}
            if include is None
            else set(include)
        )
        allowed = {"schema", "presets", "examples", "skill", "cost"}
        unknown = sorted(wanted - allowed)
        if unknown:
            raise ValueError(f"Unknown describe field: {unknown[0]}")
        dumped = manifest.model_dump(mode="json")
        detail: dict[str, Any] = {
            **dumped,
            "manifest": dumped,
            "source": entry.source,
        }
        if "schema" in wanted:
            cls = self.load_params_class(component_id)
            detail["schema"] = cls.model_json_schema()
        if "presets" in wanted:
            detail["presets"] = {
                name: self.raw_preset_data(component_id, name)
                for name in manifest.presets
            }
        if "examples" in wanted:
            detail["examples"] = self.examples(component_id)
        if "skill" in wanted:
            detail["skill"] = self.skill(component_id)
        if "cost" in wanted:
            detail["cost"] = _canon(manifest.cost)
        return detail

    def list(
        self, search: str = "", intent: str | None = None
    ) -> list[dict]:
        rows = []
        query = search.strip().lower()
        wanted_intent = intent.strip().lower() if intent else ""
        for manifest in self.manifests():
            entry = self.entry(manifest.id)
            haystack = " ".join(
                [
                    manifest.id,
                    manifest.version,
                    manifest.title,
                    manifest.summary,
                    *manifest.intents,
                    *manifest.selection,
                    *manifest.outputs,
                    *manifest.presets,
                    *manifest.providers,
                ]
            ).lower()
            if query and query not in haystack:
                continue
            if wanted_intent and wanted_intent not in haystack:
                continue
            dumped = manifest.model_dump(mode="json")
            rows.append({**dumped, "source": entry.source})
        return rows


_MODULES: dict[tuple[str, int, int], ModuleType] = {}


def _load_module(path: Path, role: str) -> ModuleType:
    if not path.is_file():
        raise ValueError(f"Missing component {role} module: {path.name}")
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _MODULES.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha1(str(path).encode()).hexdigest()[:12]
    name = f"openscissors._component_{role}_{digest}_{stat.st_mtime_ns}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load component module: {path.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    _MODULES[key] = module
    return module


def flatten_tokens(data: dict, prefix: str = "") -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in data.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            result.update(flatten_tokens(value, name))
        else:
            result[name] = _canon(value)
    return result


TOKEN_ALIASES: dict[str, tuple[str, ...]] = {
    "caption.primary_color": ("color.caption", "brand.primary", "color.text", "brand.text"),
    "caption.secondary_color": (
        "brand.secondary",
        "color.caption",
        "caption.primary_color",
        "brand.primary",
        "color.text",
    ),
    "caption.outline_color": ("color.outline", "brand.background", "color.background"),
    "caption.primary_font": ("type.caption_font", "type.font"),
    "caption.secondary_font": ("type.secondary_caption_font", "type.caption_font", "type.font"),
}


def _parse_scalar(text: str) -> JsonValue:
    value = text.strip()
    if not value:
        return ""
    if value.startswith("`") and value.endswith("`") and len(value) >= 2:
        return _parse_scalar(value[1:-1])
    if value[0] == '"' and value[-1:] == '"':
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    if value[0] == "'" and value[-1:] == "'" and len(value) >= 2:
        return value[1:-1]
    lowered = value.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none", "~"):
        return None
    if value.startswith("#"):
        return value
    try:
        parsed = json.loads(value)
        if isinstance(parsed, (str, int, float, bool, list, dict)) or parsed is None:
            return parsed
    except json.JSONDecodeError:
        pass
    return value


def _split_mapping(line: str) -> tuple[str, str] | None:
    in_quote = None
    for index, char in enumerate(line):
        if in_quote:
            if char == in_quote:
                in_quote = None
            continue
        if char in "\"'":
            in_quote = char
            continue
        if char in ":=":
            key = line[:index].strip()
            value = line[index + 1 :].strip()
            if key:
                return key, value
            return None
    return None


def _parse_yaml_like(text: str) -> dict[str, JsonValue]:
    data: dict[str, Any] = {}
    stack: list[tuple[int, dict]] = [(-1, data)]
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if stripped.startswith("- "):
            stripped = stripped[2:].strip()
        pair = _split_mapping(stripped)
        if pair is None:
            continue
        key, value = pair
        key = key.strip("\"'")
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if value == "":
            nested: dict[str, Any] = {}
            parent[key] = nested
            stack.append((indent, nested))
        else:
            parent[key] = _parse_scalar(value)
    return flatten_tokens(data)


def parse_studio_tokens(text: str) -> dict[str, JsonValue]:
    """Parse STUDIO.md front matter, JSON, TOML or key/value Markdown into tokens."""
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid STUDIO.md JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("STUDIO.md JSON must be an object")
        return flatten_tokens(data)
    if stripped.startswith("---"):
        lines = text.splitlines()
        start = next((i for i, line in enumerate(lines) if line.strip() == "---"), None)
        if start is not None:
            end = next(
                (i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"),
                None,
            )
            if end is not None:
                return _parse_yaml_like("\n".join(lines[start + 1 : end]))
    toml_like = stripped.startswith("[") or any(
        re.match(r"^\s*(?:\"[^\"]+\"|[A-Za-z0-9_.-]+)\s*=", line)
        for line in stripped.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    if toml_like:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = None
        if isinstance(data, dict):
            return flatten_tokens(data)
    tokens: dict[str, JsonValue] = {}
    headings: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped_line = raw.strip()
        if not stripped_line:
            continue
        heading = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", stripped_line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip().lower()
            title = re.sub(r"[^a-z0-9_.-]+", "_", title).strip("_")
            if level == 1:
                continue
            headings = [(lvl, name) for lvl, name in headings if lvl < level]
            if title:
                headings.append((level, title))
            continue
        if stripped_line.startswith("```"):
            continue
        item = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", stripped_line)
        pair = _split_mapping(item)
        if pair is None:
            continue
        key, value = pair
        key = key.strip().strip("\"'`")
        if not key:
            continue
        if "." not in key and headings:
            key = ".".join([name for _, name in headings] + [key])
        tokens[key.replace(" ", "_")] = _parse_scalar(value)
    return tokens


def load_studio_layers(root: Path | str) -> list[dict[str, JsonValue]]:
    """Return STUDIO.md as ordered token layers with an optional brand pack first."""
    path = Path(root) / "STUDIO.md"
    if not path.is_file():
        return []
    tokens = parse_studio_tokens(path.read_text(encoding="utf8"))
    selector = tokens.get("brand.pack", tokens.get("brand_pack"))
    if selector is None:
        return [tokens]
    if not isinstance(selector, str) or not selector:
        raise ValueError("STUDIO.md brand.pack must name a brand pack")
    from .brands import brand_tokens

    explicit = {
        key: value
        for key, value in tokens.items()
        if key not in ("brand.pack", "brand_pack")
    }
    return [brand_tokens(selector, root), explicit]


def load_studio(root: Path | str) -> dict[str, JsonValue]:
    """Resolve STUDIO.md tokens, expanding a selected bundled/local brand pack."""
    layers = load_studio_layers(root)
    merged: dict[str, JsonValue] = {}
    for layer in layers:
        merged.update(layer)
    return _canon(merged)


def _resolve_tokens(layers: list[dict[str, JsonValue]]) -> dict[str, JsonValue]:
    merged: dict[str, JsonValue] = {}
    for layer in layers:
        merged.update(layer)
    resolved = dict(merged)
    for canonical, aliases in TOKEN_ALIASES.items():
        names = (canonical, *aliases)
        found = False
        value: JsonValue = None
        # Layers are ordered from lowest to highest precedence; a later layer
        # defining any alias wins over an earlier canonical default.
        for layer in layers:
            for name in names:
                if name in layer:
                    value = layer[name]
                    found = True
                    break
        if found:
            resolved[canonical] = _canon(value)
    return resolved


class TaskRequest(Record):
    kind: Literal["analysis", "bake", "measure"] = "analysis"
    content_key: str = ""
    asset: str | None = None
    stream: Literal["audio", "video"] | None = None
    provider: str = ""
    options: dict[str, JsonValue] = {}
    description: str = ""

    @model_validator(mode="after")
    def check_key(self) -> Self:
        if not self.content_key and not (self.asset and self.provider):
            raise ValueError("A task needs a content key or asset and provider")
        return self


class InspectionHint(Record):
    kind: str = "inspect"
    reason: str
    commands: tuple[str, ...] = ()
    fallback: bool = False
    range: FrameRange | None = None
    details: dict[str, JsonValue] = {}


class Proposal(Record):
    """The typed result of a component builder before timeline ownership merge."""

    operations: tuple[Operation, ...] = ()
    generated: tuple[OwnedField, ...] = ()
    tasks: tuple[TaskRequest, ...] = ()
    affected: tuple[FrameRange, ...] = ()
    hints: tuple[InspectionHint, ...] = ()
    metadata: dict[str, JsonValue] = {}

    @model_validator(mode="after")
    def check_generated(self) -> Self:
        paths = [item.path for item in self.generated]
        if len(set(paths)) != len(paths):
            raise ValueError("Component proposal contains duplicate generated paths")
        return self


def _path_tokens(path: str) -> list[str]:
    if not isinstance(path, str) or not path.strip("/"):
        raise ValueError("Field path must be non-empty")
    return [part for part in path.strip("/").split("/") if part != ""]


def _find_list_index(items: list, selector: str) -> int | None:
    for index, item in enumerate(items):
        if isinstance(item, dict):
            identity = item.get("id")
            if identity is None:
                identity = item.get("name")
            if identity is not None and str(identity) == selector:
                return index
    return None


def get_path_doc(doc: dict, path: str) -> tuple[bool, JsonValue]:
    tokens = _path_tokens(path)
    node: Any = doc
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not isinstance(node, dict) or token not in node:
            return False, None
        child = node[token]
        if isinstance(child, list) and index + 1 < len(tokens):
            selector = tokens[index + 1]
            where = _find_list_index(child, selector)
            if where is None:
                return False, None
            node = child[where]
            index += 2
        else:
            node = child
            index += 1
    return True, _canon(node)


def _resolve_parent(doc: dict, tokens: list[str]) -> tuple[dict, str]:
    node: Any = doc
    index = 0
    while index < len(tokens) - 1:
        token = tokens[index]
        if not isinstance(node, dict) or token not in node:
            raise KeyError(token)
        child = node[token]
        if isinstance(child, list) and index + 2 < len(tokens):
            selector = tokens[index + 1]
            where = _find_list_index(child, selector)
            if where is None:
                raise KeyError(selector)
            node = child[where]
            index += 2
        else:
            node = child
            index += 1
    if not isinstance(node, dict) or tokens[-1] not in node:
        raise KeyError(tokens[-1])
    return node, tokens[-1]


def set_path_doc(doc: dict, path: str, value: JsonValue) -> None:
    tokens = _path_tokens(path)
    parent, key = _resolve_parent(doc, tokens)
    parent[key] = _canon(value)


def _object_prefix(doc: dict, path: str) -> tuple[str, dict] | None:
    tokens = _path_tokens(path)
    node: Any = doc
    index = 0
    found: tuple[str, dict] | None = None
    while index < len(tokens):
        token = tokens[index]
        if not isinstance(node, dict) or token not in node:
            break
        child = node[token]
        if isinstance(child, list) and index + 1 < len(tokens):
            selector = tokens[index + 1]
            where = _find_list_index(child, selector)
            if where is None:
                break
            found = ("/".join(tokens[:index] + [token, selector]), child[where])
            node = child[where]
            index += 2
        else:
            node = child
            index += 1
    return found


def remove_object_doc(doc: dict, object_path: str) -> JsonValue:
    tokens = _path_tokens(object_path)
    if len(tokens) < 2:
        raise KeyError(object_path)
    # Resolve the containing dictionary by walking until the final list key.
    node: Any = doc
    index = 0
    while index < len(tokens) - 2:
        token = tokens[index]
        if not isinstance(node, dict) or token not in node:
            raise KeyError(token)
        child = node[token]
        if isinstance(child, list) and index + 2 < len(tokens):
            selector = tokens[index + 1]
            where = _find_list_index(child, selector)
            if where is None:
                raise KeyError(selector)
            node = child[where]
            index += 2
        else:
            node = child
            index += 1
    list_key, selector = tokens[-2], tokens[-1]
    if not isinstance(node, dict) or list_key not in node:
        raise KeyError(list_key)
    items = node[list_key]
    if not isinstance(items, list):
        raise KeyError(list_key)
    where = _find_list_index(items, selector)
    if where is None:
        raise KeyError(selector)
    return _canon(items.pop(where))


def _clip_duration(project: Project, seq: Sequence, clip) -> Any:
    from fractions import Fraction

    if clip.nested:
        child = project.sequence(clip.asset)
        return Fraction(child.duration_frames) / child.fps
    asset = project.asset(clip.asset)
    if asset.kind != "media" or asset.duration is None:
        return None
    return asset.duration


def handle_availability(
    project: Project, seq: Sequence, clip, limit: int | None = None
) -> dict:
    from .model import _handle_ok

    max_frames = max(1, limit if limit is not None else clip.span.length)
    duration = _clip_duration(project, seq, clip)
    if duration is None:
        return {"before": max_frames, "after": max_frames, "unbounded": True}

    def available(boundary: int, toward: int, edge: int) -> int:
        for k in range(max_frames, -1, -1):
            if _handle_ok(clip, boundary + toward * k, seq.fps, duration, edge):
                return k
        return 0

    return {
        "before": available(clip.span.start, -1, clip.span.end),
        "after": available(clip.span.end, 1, clip.span.start),
        "unbounded": False,
    }


class BuildContext:
    """Immutable build inputs plus helpers shared by bundled and local builders."""

    def __init__(
        self,
        *,
        project: Project,
        root: Path,
        manifest: Manifest,
        entry: RegistryEntry,
        edit: ComponentEdit,
        existing: ComponentInstance | None,
        instance_id: str,
        preset: str,
        preset_data: dict,
        selection: ComponentSelection,
        params: BaseModel,
        params_dict: dict,
        token_layers: list[dict[str, JsonValue]],
        resolved_tokens: dict[str, JsonValue],
        token_overrides: dict[str, JsonValue],
    ):
        self.project = project
        self.root = Path(root)
        self.manifest = manifest
        self.entry = entry
        self.edit = edit
        self.existing = existing
        self.instance_id = instance_id
        self.preset = preset
        self.preset_data = preset_data
        self.selection = selection
        self.params = params
        self.params_dict = params_dict
        self.token_layers = token_layers
        self.resolved_tokens = resolved_tokens
        self.token_overrides = token_overrides
        self.sequence = project.sequence(selection.sequence)
        self._doc: dict | None = None

    @property
    def inputs(self) -> dict[str, JsonValue]:
        return self.edit.inputs

    @property
    def doc(self) -> dict:
        if self._doc is None:
            self._doc = self.project.model_dump(mode="json")
        return self._doc

    @property
    def window(self) -> FrameRange | None:
        return self.selection.range

    @property
    def duration_seconds(self):
        from fractions import Fraction

        return Fraction(self.sequence.duration_frames) / self.sequence.fps

    def tracks(
        self,
        *,
        kind: Literal["video", "audio"] | None = None,
        role: str | None = None,
    ) -> list[Track]:
        if role is not None:
            return [self.track(role, kind=kind)]
        seq = self.sequence
        by_track = {track.id: track for track in seq.tracks}
        clip_track = {
            clip.id: track.id for track in seq.tracks for clip in track.clips
        }
        ids: list[str] = []
        if self.selection.tracks:
            ids = list(self.selection.tracks)
        elif self.selection.roles:
            for value in self.selection.roles.values():
                if value in by_track:
                    ids.append(value)
                elif value in clip_track:
                    ids.append(clip_track[value])
        if not ids and self.selection.clips:
            for name in self.selection.clips:
                if name not in clip_track:
                    raise ValueError(f"Unknown clip: {name}")
                ids.append(clip_track[name])
        if not ids:
            ids = [track.id for track in seq.tracks]
        seen: set[str] = set()
        result = []
        for name in ids:
            if name in seen:
                continue
            seen.add(name)
            if name not in by_track:
                raise ValueError(f"Unknown track: {name}")
            track = by_track[name]
            if kind is not None and track.kind != kind:
                raise ValueError(f"Track {name} is not a {kind} track")
            result.append(track)
        return result

    def track(
        self,
        role_or_id: str,
        *,
        kind: Literal["video", "audio"] | None = None,
    ) -> Track:
        target = self.selection.roles.get(role_or_id, role_or_id)
        for track in self.sequence.tracks:
            if track.id == target:
                if kind is not None and track.kind != kind:
                    raise ValueError(f"Track {track.id} is not a {kind} track")
                return track
        for track in self.sequence.tracks:
            if any(clip.id == target for clip in track.clips):
                if kind is not None and track.kind != kind:
                    raise ValueError(f"Track {track.id} is not a {kind} track")
                return track
        raise ValueError(f"Unknown track or role: {role_or_id}")

    def track_for_role(
        self,
        *roles: str,
        kind: Literal["video", "audio"] | None = None,
        required: bool = True,
    ) -> Track | None:
        for role in roles:
            if role in self.selection.roles:
                return self.track(role, kind=kind)
        if required:
            raise ValueError(f"Selection requires a role named one of: {', '.join(roles)}")
        return None

    def clips(
        self,
        *,
        kind: Literal["video", "audio"] | None = None,
        tracks: list[Track] | None = None,
        selected_only: bool = True,
    ) -> list[tuple[Track, Any]]:
        lanes = tracks if tracks is not None else self.tracks(kind=kind)
        pairs = [
            (track, clip)
            for track in lanes
            if kind is None or track.kind == kind
            for clip in track.clips
        ]
        if selected_only and self.selection.clips:
            wanted = set(self.selection.clips)
            known = {clip.id for _, clip in pairs}
            missing = sorted(wanted - known)
            if missing:
                raise ValueError(f"Unknown selected clip: {missing[0]}")
            pairs = [(track, clip) for track, clip in pairs if clip.id in wanted]
        if self.selection.range is not None:
            window = self.selection.range
            pairs = [
                (track, clip)
                for track, clip in pairs
                if clip.span.start < window.end and clip.span.end > window.start
            ]
        return pairs

    def observations(
        self,
        kinds: tuple[str, ...] | list[str] | None = None,
        *,
        tracks: list[Track] | None = None,
        track_ids: list[str] | None = None,
        clip_ids: list[str] | None = None,
        assets: list[str] | None = None,
        observation_ids: tuple[str, ...] | list[str] | None = None,
        occurrence: int | None = None,
        allow_stale: bool = False,
    ) -> dict:
        if assets is None and self.selection.assets:
            assets = list(self.selection.assets)
        if observation_ids is None and self.selection.observations:
            observation_ids = self.selection.observations
        if clip_ids is None and track_ids is None:
            if self.selection.clips:
                clip_ids = list(self.selection.clips)
            elif self.selection.tracks:
                track_ids = list(self.selection.tracks)
            elif tracks is not None:
                track_ids = [track.id for track in tracks]
        elif tracks is not None and track_ids is None:
            track_ids = [track.id for track in tracks]
        result = resolve_observations(
            self.project,
            sequence=self.sequence.id,
            kinds=kinds,
            assets=assets,
            track_ids=track_ids,
            clip_ids=clip_ids,
            observation_ids=observation_ids,
            occurrence_map=self.selection.occurrences,
            occurrence=occurrence,
            allow_stale=allow_stale,
        )
        if self.selection.range is not None:
            window = self.selection.range
            result["occurrences"] = [
                row
                for row in result["occurrences"]
                if (
                    row["start"] < window.end
                    and (row["end"] is None or row["end"] > window.start)
                )
                or (row["end"] is None and window.start <= row["start"] < window.end)
            ]
        return result

    def token(self, name: str, default: JsonValue = None, *aliases: str) -> JsonValue:
        if name in self.resolved_tokens:
            return self.resolved_tokens[name]
        names = (name, *TOKEN_ALIASES.get(name, ()), *aliases)
        found = False
        value: JsonValue = default
        for layer in self.token_layers:
            for candidate in names:
                if candidate in layer:
                    value = layer[candidate]
                    found = True
                    break
        return value if found else default

    def own(self, path: str, value: JsonValue = None) -> OwnedField:
        exists, original = get_path_doc(self.doc, path)
        return OwnedField(
            path=path,
            value=_canon(value),
            original=original if exists else None,
            existed=exists,
        )

    def current(self, path: str, default: Any = None) -> Any:
        exists, value = get_path_doc(self.doc, path)
        return value if exists else default

    def original(self, path: str, default: Any = None) -> Any:
        if self.existing is not None:
            for owned in self.existing.fields:
                if owned.path == path:
                    return owned.original if owned.existed else default
        return self.current(path, default)

    def existing_paths(self) -> set[str]:
        if self.existing is None:
            return set()
        return {owned.path for owned in self.existing.fields}

    def existing_under(self, prefix: str) -> list[OwnedField]:
        if self.existing is None:
            return []
        return [owned for owned in self.existing.fields if owned.path.startswith(prefix)]


def _sanitize_id(text: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-.")
    if not value or not value[0].isalnum() and value[0] != "_":
        value = "component-" + value
    return value


def _matches_reset(path: str, patterns: tuple[str, ...], reset_all: bool) -> bool:
    if reset_all:
        return True
    for pattern in patterns:
        if pattern in ("*", "all"):
            return True
        clean = pattern.strip("/")
        if path == clean or path.startswith(clean + "/"):
            return True
    return False


def _resolve_request(
    project: Project,
    root: Path,
    edit: ComponentEdit,
    registry: Registry,
) -> tuple[RegistryEntry, str, ComponentInstance | None, str, str, ComponentSelection, dict, dict]:
    existing: ComponentInstance | None = None
    if edit.instance is not None:
        existing = next(
            (item for item in project.components if item.id == edit.instance), None
        )
        if edit.action in ("update", "reapply", "reset", "detach", "delete") and existing is None:
            raise ValueError(f"Unknown component instance: {edit.instance}")
    if edit.component is not None and existing is not None and edit.component != existing.component:
        raise ValueError("An existing component instance cannot change component ID")
    component_id = edit.component or (existing.component if existing else None)
    if component_id is None:
        raise ValueError("Component ID is required")
    entry = registry.entry(component_id)
    manifest = entry.manifest
    explicit_preset = "preset" in edit.model_fields_set
    if explicit_preset:
        preset = edit.preset or (
            "default" if "default" in manifest.presets else (manifest.presets[0] if manifest.presets else "")
        )
    elif existing is not None:
        preset = existing.preset
    else:
        preset = (
            "default" if "default" in manifest.presets else (manifest.presets[0] if manifest.presets else "")
        )
    if preset and preset not in manifest.presets:
        raise ValueError(f"Unknown preset {preset} for component {manifest.id}")
    if edit.instance is not None:
        instance_id = edit.instance
    elif existing is not None:
        instance_id = existing.id
    else:
        instance_id = _sanitize_id(component_id)
        if preset and preset != "default":
            instance_id = _sanitize_id(f"{instance_id}-{preset}")
    selection = (
        edit.selection
        if "selection" in edit.model_fields_set or existing is None
        else existing.selection
    )
    preset_data = registry.load_preset_data(manifest.id, preset)
    params_input = dict(preset_data["params"])
    if existing is not None and existing.preset == preset:
        params_input = dict(existing.params)
    params_input.update(edit.params)
    params_class = registry.load_params_class(manifest.id)
    try:
        params_obj = params_class.model_validate(params_input)
    except ValueError as exc:
        raise ValueError(f"Invalid parameters for {manifest.id}: {exc}") from exc
    params_dict = _canon(params_obj.model_dump(mode="json"))
    builtin_tokens = flatten_tokens(manifest.tokens)
    preset_tokens = flatten_tokens(preset_data["tokens"])
    studio_layers = load_studio_layers(root)
    overrides = dict(existing.token_overrides) if existing is not None else {}
    overrides.update(flatten_tokens(edit.tokens))
    overrides = _canon(overrides)
    layers = [builtin_tokens, preset_tokens, *studio_layers, overrides]
    resolved = _resolve_tokens(layers)
    return (
        entry,
        instance_id,
        existing,
        component_id,
        preset,
        selection,
        preset_data,
        {
            "params": params_obj,
            "params_dict": params_dict,
            "params_input": params_input,
            "token_layers": layers,
            "resolved": resolved,
            "overrides": overrides,
            "explicit_preset": explicit_preset,
        },
    )


def _normalize_proposal(result: Any) -> Proposal:
    if isinstance(result, Proposal):
        proposal = result
    elif isinstance(result, dict):
        proposal = Proposal.model_validate(result)
    elif hasattr(result, "model_dump"):
        proposal = Proposal.model_validate(result.model_dump())
    else:
        raise ValueError("Component builder must return a Proposal")
    return proposal


def _invoke_builder(
    registry: Registry,
    entry: RegistryEntry,
    context: BuildContext,
    preset_data: dict,
) -> Proposal:
    manifest = entry.manifest
    if manifest.builder:
        builder = registry.load_builder(manifest.id)
        proposal = _normalize_proposal(builder(context))
        return proposal
    static = {
        "operations": preset_data.get("operations") or [],
        "generated": preset_data.get("generated") or [],
        "tasks": preset_data.get("tasks") or [],
        "affected": preset_data.get("affected") or [],
        "hints": preset_data.get("hints") or [],
        "metadata": preset_data.get("metadata") or {},
    }
    return _normalize_proposal(static)


def _style_referenced(doc: dict, object_path: str) -> bool:
    tokens = _path_tokens(object_path)
    if len(tokens) < 4 or tokens[0] != "sequences" or tokens[2] != "styles":
        return False
    sequence_id = tokens[1]
    style_name = tokens[3]
    seq = next(
        (item for item in doc.get("sequences", []) if str(item.get("id")) == sequence_id),
        None,
    )
    if seq is None:
        return False
    for cue in seq.get("cues", []):
        if cue.get("style") == style_name:
            return True
        if any(part.get("style") == style_name for part in cue.get("emphasis", []) or []):
            return True
    return False


def _asset_referenced(doc: dict, asset_id: str) -> bool:
    for sequence in doc.get("sequences", []):
        for track in sequence.get("tracks", []):
            for clip in track.get("clips", []):
                if clip.get("asset") == asset_id:
                    return True
    return False


def _clip_referenced(doc: dict, clip_id: str) -> bool:
    for sequence in doc.get("sequences", []):
        for track in sequence.get("tracks", []):
            for clip in track.get("clips", []):
                if clip.get("id") == clip_id:
                    continue
                anchor = clip.get("anchor")
                if isinstance(anchor, dict) and anchor.get("target") == clip_id:
                    return True
    return False


def _cleanup_dropped_created(
    doc: dict,
    dropped: list[OwnedField],
) -> list[JsonValue]:
    groups: dict[str, list[OwnedField]] = {}
    for owned in dropped:
        if owned.existed:
            continue
        prefix = _object_prefix(doc, owned.path)
        if prefix is not None:
            groups.setdefault(prefix[0], []).append(owned)
    removed: list[JsonValue] = []
    for object_path in sorted(
        groups,
        key=lambda item: (
            -item.count("/"),
            item.split("/")[-2] == "styles",
            item,
        ),
    ):
        entries = groups[object_path]
        removable = True
        for owned in entries:
            exists, current = get_path_doc(doc, owned.path)
            if not exists or not _json_equal(current, owned.value):
                removable = False
                break
        if not removable:
            continue
        kind = object_path.split("/")[-2]
        if kind == "styles" and _style_referenced(doc, object_path):
            continue
        if kind == "assets" and _asset_referenced(doc, object_path.split("/")[-1]):
            continue
        if kind == "clips" and _clip_referenced(doc, object_path.split("/")[-1]):
            continue
        if kind == "tracks":
            exists_clips, clips = get_path_doc(doc, object_path + "/clips")
            if exists_clips and clips:
                continue
        try:
            removed.append(remove_object_doc(doc, object_path))
        except KeyError:
            pass
    return removed


def _delete_plan(
    project: Project, instance: ComponentInstance
) -> tuple[Project, dict]:
    doc = project.model_dump(mode="json")
    restored: list[str] = []
    preserved: list[dict] = []
    created: dict[str, list[tuple[OwnedField, bool, bool, Any]]] = {}
    for owned in instance.fields:
        exists, current = get_path_doc(doc, owned.path)
        unchanged = exists and _json_equal(current, owned.value)
        if owned.existed:
            if unchanged:
                try:
                    set_path_doc(doc, owned.path, owned.original)
                    restored.append(owned.path)
                except KeyError:
                    preserved.append(
                        {"path": owned.path, "reason": "missing-parent", "current": current}
                    )
            else:
                preserved.append(
                    {
                        "path": owned.path,
                        "reason": "modified",
                        "current": current if exists else None,
                        "generated": owned.value,
                    }
                )
        else:
            prefix = _object_prefix(doc, owned.path)
            if prefix is None:
                if exists and unchanged:
                    restored.append(owned.path)
                else:
                    preserved.append(
                        {"path": owned.path, "reason": "missing-object", "current": current}
                    )
            else:
                created.setdefault(prefix[0], []).append(
                    (owned, unchanged, exists, current)
                )
    removed_objects: list[dict] = []
    ordered = sorted(
        created.items(),
        key=lambda item: (
            -item[0].count("/"),
            item[0].split("/")[-2] == "styles",
            item[0],
        ),
    )
    for object_path, entries in ordered:
        if not all(not owned.existed for owned, *_ in entries) or not all(
            unchanged for _, unchanged, _, _ in entries
        ):
            preserved.append({"object": object_path, "reason": "modified"})
            continue
        kind = object_path.split("/")[-2]
        if kind == "styles" and _style_referenced(doc, object_path):
            preserved.append({"object": object_path, "reason": "referenced"})
            continue
        if kind == "assets" and _asset_referenced(doc, object_path.split("/")[-1]):
            preserved.append({"object": object_path, "reason": "referenced"})
            continue
        if kind == "clips" and _clip_referenced(doc, object_path.split("/")[-1]):
            preserved.append({"object": object_path, "reason": "referenced"})
            continue
        if kind == "tracks":
            exists_clips, clips = get_path_doc(doc, object_path + "/clips")
            if exists_clips and clips:
                preserved.append({"object": object_path, "reason": "non-empty"})
                continue
        try:
            removed = remove_object_doc(doc, object_path)
            removed_objects.append({"path": object_path, "object": removed})
        except KeyError:
            preserved.append({"object": object_path, "reason": "missing"})
    doc["components"] = [
        item for item in doc.get("components", []) if item.get("id") != instance.id
    ]
    try:
        updated = Project.model_validate(doc)
    except ValueError as exc:
        raise ValueError(f"Deleting component {instance.id} failed validation: {exc}") from exc
    report = {
        "action": "delete",
        "component": instance.component,
        "version": instance.version,
        "instance": instance.id,
        "detached": False,
        "removed_objects": removed_objects,
        "restored_fields": restored,
        "preserved": preserved,
        "operations": [],
        "generated": [],
        "tasks": [],
        "affected": [],
        "hints": [],
    }
    return updated, report


def _detach_plan(project: Project, instance: ComponentInstance) -> tuple[Project, dict]:
    doc = project.model_dump(mode="json")
    doc["components"] = [
        item for item in doc.get("components", []) if item.get("id") != instance.id
    ]
    updated = Project.model_validate(doc)
    report = {
        "action": "detach",
        "component": instance.component,
        "version": instance.version,
        "instance": instance.id,
        "detached": True,
        "removed_objects": [],
        "restored_fields": [],
        "preserved": [],
        "operations": [],
        "generated": [],
        "tasks": [],
        "affected": [],
        "hints": [],
    }
    return updated, report


def _merge_reapply(
    *,
    project: Project,
    candidate: Project,
    existing: ComponentInstance | None,
    proposal: Proposal,
    instance_id: str,
    manifest: Manifest,
    preset: str,
    selection: ComponentSelection,
    params_dict: dict,
    resolved_tokens: dict,
    token_overrides: dict,
    edit: ComponentEdit,
) -> tuple[Project, ComponentInstance, dict]:
    before_doc = project.model_dump(mode="json")
    doc = candidate.model_dump(mode="json")
    old_fields = {owned.path: owned for owned in (existing.fields if existing else ())}
    old_manual: dict[str, bool] = {}
    before_values: dict[str, tuple[bool, JsonValue]] = {}
    for path, owned in old_fields.items():
        exists, value = get_path_doc(before_doc, path)
        before_values[path] = (exists, value)
        old_manual[path] = not (exists and _json_equal(value, owned.value))
    reset_all = edit.action == "reset" and not edit.reset
    overrides: list[dict] = []
    updated_paths: list[str] = []
    reset_done: list[str] = []
    stored_fields: list[OwnedField] = []
    new_paths: set[str] = set()
    for spec in proposal.generated:
        path = spec.path
        new_paths.add(path)
        old = old_fields.get(path)
        if old is not None:
            original, existed = old.original, old.existed
        else:
            original_exists, original_value = get_path_doc(before_doc, path)
            original = original_value if original_exists else None
            existed = original_exists
        reset_match = _matches_reset(path, edit.reset, reset_all)
        has_candidate, candidate_value = get_path_doc(doc, path)
        manual = old is not None and old_manual.get(path, False)
        if manual and not reset_match:
            exists_before, before_value = before_values[path]
            restored = False
            if exists_before:
                try:
                    set_path_doc(doc, path, before_value)
                    restored = True
                except KeyError:
                    restored = False
            overrides.append(
                {
                    "path": path,
                    "current": before_value if exists_before else None,
                    "generated": candidate_value if has_candidate else None,
                    "retained": old.value,
                    "restored": restored,
                }
            )
            stored_fields.append(
                OwnedField(
                    path=path,
                    value=old.value,
                    original=original,
                    existed=existed,
                )
            )
            continue
        if not has_candidate:
            raise ValueError(f"Component proposal did not generate field: {path}")
        stored_fields.append(
            OwnedField(
                path=path,
                value=candidate_value,
                original=original,
                existed=existed,
            )
        )
        updated_paths.append(path)
        if manual and reset_match:
            reset_done.append(path)
    dropped: list[OwnedField] = []
    for path, owned in old_fields.items():
        if path in new_paths:
            continue
        exists_before, value_before = before_values[path]
        if old_manual.get(path, False):
            if exists_before:
                try:
                    set_path_doc(doc, path, value_before)
                except KeyError:
                    pass
            overrides.append(
                {
                    "path": path,
                    "current": value_before if exists_before else None,
                    "generated": None,
                    "retained": owned.value,
                    "restored": False,
                }
            )
            continue
        if owned.existed:
            try:
                set_path_doc(doc, path, owned.original)
            except KeyError:
                pass
        else:
            dropped.append(owned)
    if dropped:
        _cleanup_dropped_created(doc, dropped)
    metadata = proposal.metadata or (existing.metadata if existing else {})
    instance = ComponentInstance(
        id=instance_id,
        component=manifest.id,
        version=manifest.version,
        preset=preset,
        sequence=selection.sequence,
        selection=selection,
        params=_canon(params_dict),
        tokens=_canon(resolved_tokens),
        token_overrides=_canon(token_overrides),
        fields=tuple(sorted(stored_fields, key=lambda item: item.path)),
        metadata=_canon(metadata),
    )
    components = [
        item for item in doc.get("components", []) if item.get("id") != instance_id
    ]
    components.append(instance.model_dump(mode="json"))
    doc["components"] = components
    try:
        updated = Project.model_validate(doc)
    except ValueError as exc:
        raise ValueError(
            f"Applying component {manifest.id} produced an invalid project: {exc}"
        ) from exc
    return updated, instance, {
        "updated": sorted(updated_paths),
        "overrides": overrides,
        "reset": sorted(reset_done),
    }


def plan_component(
    project: Project,
    root: Path | str,
    edit: ComponentEdit,
    registry: Registry | None = None,
) -> ComponentPlan:
    """Resolve, build and merge one component edit without mutating the input."""
    root_path = Path(root).resolve()
    registry = registry or Registry(root_path)
    existing: ComponentInstance | None = None
    if edit.instance is not None:
        existing = next(
            (item for item in project.components if item.id == edit.instance), None
        )
    if edit.action == "detach":
        if existing is None:
            raise ValueError(f"Unknown component instance: {edit.instance}")
        updated, report = _detach_plan(project, existing)
        return ComponentPlan(
            project=updated,
            report=report,
            instance=None,
            manifest=registry.manifest(existing.component) if existing.component in registry.entries() else None,
        )
    if edit.action == "delete":
        if existing is None:
            raise ValueError(f"Unknown component instance: {edit.instance}")
        updated, report = _delete_plan(project, existing)
        return ComponentPlan(
            project=updated,
            report=report,
            instance=None,
            manifest=registry.manifest(existing.component) if existing.component in registry.entries() else None,
        )
    (
        entry,
        instance_id,
        existing,
        component_id,
        preset,
        selection,
        preset_data,
        resolved,
    ) = _resolve_request(project, root_path, edit, registry)
    manifest = entry.manifest
    if edit.action in ("update", "reapply", "reset") and existing is None:
        raise ValueError(f"Unknown component instance: {edit.instance}")
    context = BuildContext(
        project=project,
        root=root_path,
        manifest=manifest,
        entry=entry,
        edit=edit,
        existing=existing,
        instance_id=instance_id,
        preset=preset,
        preset_data=preset_data,
        selection=selection,
        params=resolved["params"],
        params_dict=resolved["params_dict"],
        token_layers=resolved["token_layers"],
        resolved_tokens=resolved["resolved"],
        token_overrides=resolved["overrides"],
    )
    proposal = _invoke_builder(registry, entry, context, preset_data)
    # Populate original values for static builders that did not use context.own.
    before_doc = project.model_dump(mode="json")
    old_by_path = {owned.path: owned for owned in (existing.fields if existing else ())}
    generated_specs = []
    for owned in proposal.generated:
        if owned.path in old_by_path:
            old = old_by_path[owned.path]
            owned = _change(owned, original=old.original, existed=old.existed)
        else:
            exists, value = get_path_doc(before_doc, owned.path)
            owned = _change(owned, original=value if exists else None, existed=exists)
        generated_specs.append(owned)
    if tuple(generated_specs) != proposal.generated:
        proposal = _change(proposal, generated=tuple(generated_specs))
    candidate = _apply_batch(project, proposal.operations, root=root_path)
    updated, instance, merge_report = _merge_reapply(
        project=project,
        candidate=candidate,
        existing=existing,
        proposal=proposal,
        instance_id=instance_id,
        manifest=manifest,
        preset=preset,
        selection=selection,
        params_dict=resolved["params_dict"],
        resolved_tokens=resolved["resolved"],
        token_overrides=resolved["overrides"],
        edit=edit,
    )
    report = {
        "action": edit.action,
        "component": manifest.id,
        "version": manifest.version,
        "preset": preset,
        "instance": instance.model_dump(mode="json"),
        "params": resolved["params_dict"],
        "tokens": resolved["resolved"],
        "operations": [op.model_dump(mode="json") for op in proposal.operations],
        "generated": [item.model_dump(mode="json") for item in instance.fields],
        "tasks": [task.model_dump(mode="json") for task in proposal.tasks],
        "affected": [span.model_dump(mode="json") for span in proposal.affected],
        "hints": [hint.model_dump(mode="json") for hint in proposal.hints],
        "updated": merge_report["updated"],
        "overrides": merge_report["overrides"],
        "reset": merge_report["reset"],
        "detached": False,
        "metadata": instance.metadata,
    }
    return ComponentPlan(
        project=updated,
        report=report,
        proposal=proposal,
        manifest=manifest,
        params=resolved["params_dict"],
        tokens=resolved["resolved"],
        instance=instance,
    )


def apply_component(
    project: Project,
    root: Path | str,
    edit: ComponentEdit,
    registry: Registry | None = None,
) -> tuple[Project, dict]:
    plan = plan_component(project, root, edit, registry)
    result = _change(plan.project, revision=project.revision + 1) if plan.project != project else plan.project
    report = {**plan.report, "revision": result.revision}
    return result, report


def list_components(
    root: Path | str | None = None,
    search: str = "",
    intent: str | None = None,
    registry: Registry | None = None,
) -> list[dict]:
    registry = registry or Registry(root)
    return registry.list(search, intent)


def get_component(
    component_id: str,
    root: Path | str | None = None,
    include: list[str] | tuple[str, ...] | None = None,
    registry: Registry | None = None,
) -> dict:
    registry = registry or Registry(root)
    return registry.describe(component_id, include)


def inspect_instances(
    project: Project,
    *,
    search: str = "",
    instance: str | None = None,
    component: str | None = None,
) -> dict:
    doc = project.model_dump(mode="json")
    rows = []
    overrides: list[dict] = []
    query = search.strip().lower()
    for record in project.components:
        if instance is not None and record.id != instance:
            continue
        if component is not None and record.component != component:
            continue
        manual = []
        for owned in record.fields:
            exists, current = get_path_doc(doc, owned.path)
            if not exists or not _json_equal(current, owned.value):
                manual.append(
                    {
                        "instance": record.id,
                        "path": owned.path,
                        "generated": owned.value,
                        "current": current if exists else None,
                        "missing": not exists,
                    }
                )
        row = {
            "instance": record.id,
            **record.model_dump(mode="json"),
            "overrides": manual,
        }
        if query:
            haystack = json.dumps(row, ensure_ascii=False, sort_keys=True).lower()
            if query not in haystack:
                continue
        rows.append(row)
        overrides.extend(manual)
    return {
        "revision": project.revision,
        "instances": rows,
        "overrides": overrides,
    }


def source_handles(
    project: Project,
    *,
    sequence: str = "main",
    search: str = "",
    clip_id: str | None = None,
    asset_id: str | None = None,
) -> dict:
    seq = project.sequence(sequence)
    query = search.strip().lower()
    rows = []
    for track in seq.tracks:
        for clip in track.clips:
            if clip_id is not None and clip.id != clip_id:
                continue
            if asset_id is not None and clip.asset != asset_id:
                continue
            availability = handle_availability(project, seq, clip)
            source_in = clip.map_time(clip.span.start, seq.fps)
            source_out = clip.map_time(clip.span.end, seq.fps)
            row = {
                "sequence": seq.id,
                "track": track.id,
                "kind": track.kind,
                "clip": clip.id,
                "asset": clip.asset,
                "span": clip.span.model_dump(mode="json"),
                "source_in": str(source_in),
                "source_out": str(source_out),
                "rate": str(clip.rate),
                "end_rate": None if clip.end_rate is None else str(clip.end_rate),
                "handle_before_frames": availability["before"],
                "handle_after_frames": availability["after"],
                "handle_before_seconds": str(Fraction(availability["before"]) / seq.fps),
                "handle_after_seconds": str(Fraction(availability["after"]) / seq.fps),
                "unbounded": availability["unbounded"],
            }
            if query and query not in json.dumps(row, sort_keys=True).lower():
                continue
            rows.append(row)
    return {"revision": project.revision, "sequence": seq.id, "clips": rows}
