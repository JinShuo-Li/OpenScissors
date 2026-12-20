"""Dependency discovery and packaging policy planning."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from ..delivery import (
    _asset_resource_paths,
    sha256_file,
)
from ..model import Project
from ._constants import _KIND_RE, _KNOWN_KINDS, _PATHLIKE_META, _RESERVED_EXTRA_KEYS, POLICIES
from ._licenses import _finalize_licenses, _normalize_license
from ._strict import (
    _digest_file,
    _is_absolute_like,
    _portable_path,
    _resolved,
    _safe_basename,
    _scan_directory,
    _slug,
    validate_finite,
)


def _component_packages(root: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    directories = [
        (Path(__file__).with_name("packages"), "bundled"),
        (root / ".osc" / "components", "local"),
    ]
    for base, origin in directories:
        if not base.is_dir():
            continue
        for manifest_path in sorted(base.rglob("component.toml")):
            try:
                data = tomllib.loads(manifest_path.read_text(encoding="utf8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            component_id = data.get("id")
            if not isinstance(component_id, str) or not component_id:
                continue
            found[component_id] = {
                "directory": manifest_path.parent.resolve(),
                "version": str(data.get("version", "0.0.0")),
                "title": data.get("title"),
                "origin": origin,
            }
    return found




def _new_raw_dep(
    *,
    dep_id: str,
    kind: str,
    label: str,
    owners: tuple[str, ...] | list[str] = (),
    origin: str = "project",
    embedded: bool = False,
    required: bool = True,
    location: Path | None = None,
    path: str | None = None,
    outside_root: bool = False,
    directory: bool = False,
    metadata: dict | None = None,
    license_spec: dict | None = None,
    redistributable: bool | None = None,
    declared_policy: str | None = None,
    frozen_path: Path | None = None,
    exclude: tuple[str, ...] = (),
    expected_sha256: str | None = None,
) -> dict:
    online = True
    sha256 = None
    size = None
    files = None
    if not embedded:
        if location is None:
            online = False
            files = [] if directory else None
        elif directory or location.is_dir():
            if location.is_dir():
                scan = _scan_directory(location, exclude=exclude)
                online = True
                sha256 = scan["sha256"]
                size = scan["size"]
                files = scan["files"]
            else:
                online = False
                files = []
        elif location.is_file():
            online = True
            sha256, size = _digest_file(location)
            files = None
        else:
            online = False
            files = None
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
            raise ValueError(f"Expected SHA-256 for {dep_id} must be 64 hex characters")
        if online and sha256 != expected_sha256:
            raise ValueError(f"Checksum mismatch for dependency {dep_id}")
    if declared_policy is not None and declared_policy not in POLICIES:
        raise ValueError(f"Unknown policy {declared_policy!r} for dependency {dep_id}")
    return {
        "id": dep_id,
        "kind": kind,
        "label": label,
        "owners": sorted(set(owners)),
        "origin": origin,
        "embedded": bool(embedded),
        "required": bool(required),
        "path": path,
        "outside_root": bool(outside_root),
        "online": bool(online),
        "sha256": sha256,
        "size": size,
        "files": files,
        "metadata": dict(metadata or {}),
        "license": license_spec,
        "redistributable": redistributable,
        "declared_policy": declared_policy,
        "_location": location,
        "_frozen_path": frozen_path,
        "_exclude": tuple(exclude),
    }




def _plan_dependencies(
    project: Project,
    root: Path,
    *,
    policies: dict[str, str] | None = None,
    default_policy: str = "include",
    extra_dependencies: tuple[dict, ...] | list[dict] = (),
    licenses: Any = None,
    allow_missing: bool = False,
    allow_non_redistributable: bool = False,
    freeze_provider=None,
    verify_sources: bool = True,
) -> dict:
    if default_policy not in POLICIES:
        raise ValueError("default_policy must be include, reference or freeze")
    policies = dict(policies or {})
    for key, value in policies.items():
        if not isinstance(key, str) or not key:
            raise ValueError("Policy keys must be dependency IDs or kinds")
        if value not in POLICIES:
            raise ValueError(
                f"Unknown policy {value!r} for {key!r}; use include, reference or freeze"
            )
    warnings: list[dict] = []
    raw_deps: list[dict] = []
    seen: set[str] = set()

    def add(dep: dict) -> dict:
        if dep["id"] in seen:
            raise ValueError(f"Duplicate dependency ID: {dep['id']}")
        seen.add(dep["id"])
        raw_deps.append(dep)
        return dep

    # Media, source art, proxies and compositions referenced by assets.
    for asset in project.assets:
        embedded = asset.kind in ("solid", "card")
        if embedded:
            add(
                _new_raw_dep(
                    dep_id=f"embedded:{asset.id}",
                    kind="embedded_asset",
                    label=f"Embedded {asset.kind} asset {asset.id}",
                    owners=(f"asset:{asset.id}",),
                    origin="project",
                    embedded=True,
                )
            )
            continue
        location = _resolved(asset.path, root)
        portable, outside = _portable_path(location, root, asset.id, asset.kind)
        kind = "source_art" if asset.kind == "image" else "media"
        dep = add(
            _new_raw_dep(
                dep_id=f"asset:{asset.id}",
                kind=kind,
                label=f"Asset {asset.id} ({asset.kind})",
                owners=(f"asset:{asset.id}",),
                location=location,
                path=portable,
                outside_root=outside,
            )
        )
        if (
            verify_sources
            and dep["online"]
            and asset.info.fingerprint
            and dep["sha256"] != asset.info.fingerprint
        ):
            raise ValueError(
                f"Source fingerprint mismatch for asset {asset.id}: "
                f"expected {asset.info.fingerprint}, observed {dep['sha256']}"
            )
        if asset.proxy:
            proxy_location = _resolved(asset.proxy, root)
            proxy_portable, proxy_outside = _portable_path(
                proxy_location, root, f"{asset.id}-proxy", "proxy"
            )
            add(
                _new_raw_dep(
                    dep_id=f"proxy:{asset.id}",
                    kind="proxy",
                    label=f"Proxy for {asset.id}",
                    owners=(f"proxy:{asset.id}",),
                    location=proxy_location,
                    path=proxy_portable,
                    outside_root=proxy_outside,
                    required=False,
                )
            )
        if asset.motion:
            motion_location = _resolved(asset.motion.directory, root)
            motion_portable, motion_outside = _portable_path(
                motion_location, root, f"{asset.id}-composition", "composition"
            )
            add(
                _new_raw_dep(
                    dep_id=f"composition:{asset.id}",
                    kind="composition",
                    label=f"Composition for {asset.id}",
                    owners=(f"composition:{asset.id}",),
                    location=motion_location,
                    path=motion_portable,
                    outside_root=motion_outside,
                    directory=True,
                    required=False,
                    metadata={
                        "entry": asset.motion.entry,
                        "composition": asset.motion.composition,
                        "props_json": asset.motion.props_json,
                        "opaque": asset.motion.opaque,
                    },
                )
            )

    # Fonts and LUTs shared by owners resolve to one dependency per file.
    resource_by_resolved: dict[tuple[str, str], dict] = {}
    for entry in _asset_resource_paths(project, root):
        kind = entry["kind"]
        location = Path(entry["resolved"]).resolve(strict=False)
        key = (kind, str(location))
        existing = resource_by_resolved.get(key)
        if existing is not None:
            if entry["owner"] not in existing["owners"]:
                existing["owners"] = sorted({*existing["owners"], entry["owner"]})
            continue
        portable, outside = _portable_path(location, root, entry["owner"], kind)
        dep_id = f"{kind}:{portable}"
        if dep_id in seen:
            portable = f"external/{_slug(entry['owner'], kind)}/{_safe_basename(location.name)}"
            dep_id = f"{kind}:{portable}"
        dep = add(
            _new_raw_dep(
                dep_id=dep_id,
                kind=kind,
                label=f"{kind.upper()} {_safe_basename(location.name)}",
                owners=(entry["owner"],),
                location=location,
                path=portable,
                outside_root=outside,
            )
        )
        resource_by_resolved[key] = dep

    # Components: bundled packages need no external bytes; local packages are
    # carried as a directory so the engine discovers them after installation.
    component_packages = _component_packages(root)
    component_instances: dict[str, list[str]] = {}
    for instance in project.components:
        info = component_packages.get(instance.component)
        version = info["version"] if info else instance.version
        dep_id = f"component:{instance.component}@{version}"
        component_instances.setdefault(dep_id, []).append(instance.id)
        if any(dep["id"] == dep_id for dep in raw_deps):
            continue
        if info is None:
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Component {instance.component} {version}",
                    origin="project",
                    embedded=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "origin": "unknown",
                        "available": False,
                    },
                )
            )
            warnings.append(
                {
                    "code": "component_unavailable",
                    "dependency": dep_id,
                    "message": f"Component {instance.component} {version} is not installed",
                }
            )
        elif info["origin"] == "bundled":
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Component {instance.component} {version}",
                    origin="project",
                    embedded=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "title": info.get("title"),
                        "origin": "bundled",
                    },
                )
            )
        else:
            location = info["directory"]
            try:
                portable = location.relative_to(root).as_posix()
                outside = False
            except ValueError:
                portable = f"external/{_slug(dep_id, 'component')}/{_safe_basename(location.name)}"
                outside = True
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Local component {instance.component} {version}",
                    origin="project",
                    location=location,
                    path=portable,
                    outside_root=outside,
                    directory=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "title": info.get("title"),
                        "origin": "local",
                        "instances": [],
                    },
                )
            )
    for dep in raw_deps:
        if dep["kind"] == "component":
            instances = sorted(component_instances.get(dep["id"], []))
            dep["metadata"]["instances"] = instances

    # Extra caller-declared dependencies (sound banks, frozen audio, external
    # media, tools, etc.).
    extra_required_tools: set[str] = set()
    for index, spec in enumerate(extra_dependencies):
        if not isinstance(spec, dict):
            raise ValueError(f"Extra dependency #{index} must be an object")
        dep_id = spec.get("id")
        kind = spec.get("kind")
        if not isinstance(dep_id, str) or not dep_id:
            raise ValueError(f"Extra dependency #{index} requires a non-empty id")
        if not isinstance(kind, str) or not _KIND_RE.match(kind):
            raise ValueError(f"Extra dependency {dep_id} has an invalid kind")
        if dep_id in seen:
            raise ValueError(f"Duplicate dependency ID: {dep_id}")
        if "path" not in spec:
            raise ValueError(f"Extra dependency {dep_id} requires a path")
        raw_path = Path(str(spec["path"]))
        location = raw_path if raw_path.is_absolute() else (root / raw_path)
        location = location.resolve(strict=False)
        portable, outside = _portable_path(location, root, dep_id, kind)
        metadata: dict[str, Any] = {}
        for key, value in spec.items():
            if key in _RESERVED_EXTRA_KEYS or key == "metadata":
                continue
            metadata[key] = value
        if isinstance(spec.get("metadata"), dict):
            metadata.update(spec["metadata"])
        validate_finite(metadata, f"dependency {dep_id} metadata")
        for key, value in metadata.items():
            if (
                isinstance(value, str)
                and key.lower().endswith(_PATHLIKE_META)
                and _is_absolute_like(value)
            ):
                raise ValueError(
                    f"Metadata for dependency {dep_id} would disclose a local path ({key})"
                )
        license_spec = _normalize_license(
            spec.get("license"), root=root, label=f"license for {dep_id}"
        )
        redistributable = spec.get("redistributable")
        if redistributable is not None and not isinstance(redistributable, bool):
            raise ValueError(f"redistributable for {dep_id} must be boolean or null")
        frozen_path = None
        if spec.get("frozen_path") is not None:
            raw_frozen = Path(str(spec["frozen_path"]))
            frozen_path = (
                raw_frozen if raw_frozen.is_absolute() else root / raw_frozen
            ).resolve(strict=False)
        exclude = spec.get("exclude") or ()
        if not isinstance(exclude, (list, tuple)) or not all(
            isinstance(item, str) for item in exclude
        ):
            raise ValueError(f"exclude for {dep_id} must be a list of directory names")
        tools_for_dep = metadata.get("requires_tools") or []
        if not isinstance(tools_for_dep, (list, tuple)) or not all(
            isinstance(item, str) and item for item in tools_for_dep
        ):
            raise ValueError(f"requires_tools for {dep_id} must be a list of tool names")
        extra_required_tools.update(tools_for_dep)
        directory = bool(spec.get("directory")) or str(spec["path"]).endswith(("/", os.sep))
        if location.is_dir():
            directory = True
        expected = spec.get("expected_sha256") or spec.get("sha256")
        if expected is not None and not isinstance(expected, str):
            raise ValueError(f"sha256 for {dep_id} must be a hex string")
        owners = spec.get("owners") or ()
        if not isinstance(owners, (list, tuple)) or not all(isinstance(o, str) for o in owners):
            raise ValueError(f"owners for {dep_id} must be a list of owner keys")
        add(
            _new_raw_dep(
                dep_id=dep_id,
                kind=kind,
                label=str(spec.get("label") or dep_id),
                owners=tuple(owners),
                origin="dependency",
                required=bool(spec.get("required", True)),
                location=location,
                path=portable,
                outside_root=outside,
                directory=directory,
                metadata=metadata,
                license_spec=license_spec,
                redistributable=redistributable,
                declared_policy=spec.get("policy"),
                frozen_path=frozen_path,
                exclude=tuple(exclude),
                expected_sha256=expected,
            )
        )

    # Validate policy keys against actual dependency IDs and kinds.
    kinds = {dep["kind"] for dep in raw_deps} | _KNOWN_KINDS
    ids = {dep["id"] for dep in raw_deps}
    for key in policies:
        if key not in ids and key not in kinds and key != "default":
            raise ValueError(f"Policy refers to unknown dependency or kind: {key}")

    # Attach license mapping or standalone list.
    standalone: list[tuple[dict, list[str]]] = []
    if licenses is not None:
        if isinstance(licenses, dict):
            by_id = {dep["id"]: dep for dep in raw_deps}
            for key, spec in licenses.items():
                if key not in by_id:
                    raise ValueError(f"licenses refers to unknown dependency: {key}")
                by_id[key]["license"] = _normalize_license(
                    spec, root=root, label=f"license for {key}"
                )
        elif isinstance(licenses, list):
            for index, item in enumerate(licenses):
                if not isinstance(item, dict):
                    raise ValueError(f"licenses entry #{index} must be an object")
                attached = item.get("dependencies") or item.get("depends_on") or []
                if not isinstance(attached, (list, tuple)) or not all(
                    isinstance(value, str) for value in attached
                ):
                    raise ValueError(
                        "license dependencies must be a list of dependency IDs"
                    )
                unknown = [value for value in attached if value not in ids]
                if unknown:
                    raise ValueError(
                        f"license refers to unknown dependencies: {', '.join(unknown)}"
                    )
                spec = {
                    key: value
                    for key, value in item.items()
                    if key not in ("dependencies", "depends_on")
                }
                normalized = _normalize_license(
                    spec, root=root, label=f"license entry #{index}"
                )
                assert normalized is not None
                standalone.append((normalized, list(attached)))
        else:
            raise ValueError("licenses must be a mapping or a list")

    licenses_doc = _finalize_licenses(raw_deps, standalone)

    sources: dict[str, Path | None] = {}
    locations: dict[str, Path | None] = {}
    clean_deps: list[dict] = []
    required_tools: set[str] = set(extra_required_tools)
    for dep in raw_deps:
        dep_id = dep["id"]
        locations[dep_id] = dep["_location"]
        if dep["embedded"]:
            policy = "include"
        else:
            policy = (
                policies.get(dep_id)
                or policies.get(dep["kind"])
                or policies.get("default")
                or dep.get("declared_policy")
                or default_policy
            )
        if policy not in POLICIES:
            raise ValueError(f"Unknown policy {policy!r} for dependency {dep_id}")
        redistributable = dep.get("redistributable")
        if redistributable is None and dep.get("license"):
            redistributable = dep["license"].get("redistributable")
        if redistributable is not None and not isinstance(redistributable, bool):
            raise ValueError(f"redistributable for {dep_id} must be boolean or null")
        if policy in ("include", "freeze") and redistributable is False:
            if not allow_non_redistributable:
                raise ValueError(
                    f"Dependency {dep_id} is marked non-redistributable; "
                    "choose policy 'reference' or allow_non_redistributable=True"
                )
            warnings.append(
                {
                    "code": "redistribution_override",
                    "dependency": dep_id,
                    "message": f"Dependency {dep_id} is bundled despite a non-redistributable license",
                }
            )
        frozen = policy == "freeze"
        source = dep["_location"]
        if frozen:
            frozen_path = dep["_frozen_path"]
            if frozen_path is not None:
                if frozen_path.exists():
                    source = frozen_path
                else:
                    source = None
            elif dep["kind"] == "sound_bank":
                if freeze_provider is None:
                    raise ValueError(
                        f"Freezing sound bank {dep_id} requires frozen_path or freeze_provider "
                        "(supply rendered frozen audio)"
                    )
                if dep["_location"] is not None and dep["_location"].exists():
                    produced = freeze_provider(
                        {
                            "id": dep_id,
                            "kind": dep["kind"],
                            "label": dep["label"],
                            "path": dep["path"],
                            "sha256": dep["sha256"],
                            "metadata": dict(dep["metadata"]),
                        },
                        dep["_location"],
                    )
                    if produced is None:
                        raise ValueError(
                            f"freeze_provider returned no path for dependency {dep_id}"
                        )
                    produced_path = Path(produced)
                    if not produced_path.is_absolute():
                        produced_path = root / produced_path
                    produced_path = produced_path.resolve(strict=False)
                    if not produced_path.exists():
                        raise FileNotFoundError(
                            f"freeze_provider did not produce frozen audio for {dep_id}"
                        )
                    source = produced_path
                else:
                    source = None
            # Otherwise a freeze snapshots the source file/directory bytes.

        online = dep["online"]
        if (
            not dep["embedded"]
            and policy in ("include", "freeze")
            and (source is None or not source.exists())
        ):
            if dep["required"] and not allow_missing:
                raise FileNotFoundError(
                    f"Missing dependency {dep_id} ({dep['kind']}): {dep['path']}"
                )
            warnings.append(
                {
                    "code": "missing_dependency",
                    "dependency": dep_id,
                    "message": f"Dependency {dep_id} is offline and was not bundled",
                }
            )
        elif not dep["embedded"] and policy == "reference" and not online:
            warnings.append(
                {
                    "code": "missing_reference",
                    "dependency": dep_id,
                    "message": f"Referenced dependency {dep_id} is offline at manifest creation",
                }
            )
        if dep["kind"] == "proxy" and not dep["online"]:
            warnings.append(
                {
                    "code": "proxy_missing",
                    "dependency": dep_id,
                    "message": f"Proxy for {dep_id.split(':', 1)[-1]} is missing",
                }
            )
        sources[dep_id] = source
        frozen_sha256 = None
        if frozen and source is not None and source.exists():
            if source.is_dir():
                scan = _scan_directory(source, exclude=dep["_exclude"])
                frozen_sha256 = scan["sha256"]
            else:
                frozen_sha256 = sha256_file(source)
        clean_deps.append(
            {
                "id": dep_id,
                "kind": dep["kind"],
                "label": dep["label"],
                "policy": policy,
                "required": dep["required"],
                "embedded": dep["embedded"],
                "online": online,
                "redistributable": redistributable,
                "license": dep.get("license"),
                "path": dep["path"],
                "bundle_path": None,
                "outside_root": dep["outside_root"],
                "sha256": dep["sha256"],
                "size": dep["size"],
                "files": dep["files"],
                "frozen": frozen,
                "frozen_sha256": frozen_sha256,
                "owners": dep["owners"],
                "origin": dep["origin"],
                "metadata": dep["metadata"],
                "redistribution_override": bool(
                    any(
                        item.get("code") == "redistribution_override"
                        and item.get("dependency") == dep_id
                        for item in warnings
                    )
                ),
            }
        )
    clean_deps.sort(key=lambda item: item["id"])
    return {
        "deps": clean_deps,
        "sources": sources,
        "locations": locations,
        "licenses": licenses_doc,
        "warnings": warnings,
        "required_tools": sorted(required_tools),
    }
