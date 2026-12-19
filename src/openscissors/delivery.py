"""Relinkable project delivery bundles with verified, content-addressed media.

A delivery is a deterministic directory or archive containing a portable
project document, a source manifest with SHA-256 fingerprints and sizes, either
copied content-addressed media or external references, optional proxies and
offline stub descriptors, a saved selection/reference preview and checksums.
No project history or generated cache is copied into the bundle.

Archive extraction is guarded against path traversal and special members. The
module keeps paths scoped to the bundle root and never executes project code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from .manifest import source_manifest
from .manifest import verify as verify_sources
from .model import Asset, Project, Sequence
from .store import Document
from .timing import FrameRange

DELIVERY_FORMAT = "openscissors.delivery/1"
SELECTION_FORMAT = "openscissors.selection/1"
PREVIEW_FORMAT = "openscissors.preview/1"
ARCHIVE_FORMATS = {"zip", "tar", "tar.gz", "tgz"}
_SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
_TRAVERSAL_LIMIT = 64


def json_text(value: Any) -> str:
    """Canonical deterministic JSON text with a trailing newline."""
    return (
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False)
        + "\n"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _file_record(path: Path, relative: str) -> dict:
    return {"path": relative, "size": path.stat().st_size, "sha256": sha256_file(path)}


def safe_relative_path(value: str) -> PurePosixPath:
    """Validate a bundle-relative path and reject traversal or absolute forms."""
    if not isinstance(value, str) or not value:
        raise ValueError("Bundle path must be a non-empty string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError(f"Unsafe bundle path: {value!r}")
    if "\\" in value:
        raise ValueError(f"Unsafe bundle path (backslash): {value!r}")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError(f"Unsafe bundle path (absolute): {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe bundle path (segment): {value!r}")
    path = PurePosixPath(*parts)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe bundle path: {value!r}")
    return path


def resolve_within(root: Path, relative: str | Path) -> Path:
    """Resolve a validated bundle-relative path, refusing symlink escapes."""
    root = Path(root).resolve()
    relative_path = safe_relative_path(str(relative).replace(os.sep, "/"))
    target = (root / relative_path).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"Path escapes bundle root: {relative}")
    return target


def _safe_suffix(path: Path) -> str:
    suffix = path.suffix.lower()
    return suffix if _SAFE_SUFFIX.fullmatch(suffix) else ""


def _safe_filename(value: str, fallback: str = "file") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return cleaned[:80] or fallback


def _deterministic_zip(
    files: dict[str, bytes], output: Path, modes: dict[str, int]
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with zipfile.ZipFile(temporary, "w") as archive:
            for relative in sorted(files):
                name = safe_relative_path(relative).as_posix()
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                mode = modes.get(relative, 0o644)
                info.external_attr = (0o100000 | mode) << 16
                info.create_system = 3
                archive.writestr(info, files[relative], compresslevel=9)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def _deterministic_tar(
    files: dict[str, bytes],
    output: Path,
    modes: dict[str, int],
    *,
    gzip_compress: bool,
) -> None:
    import gzip
    import io

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with temporary.open("wb") as raw:
            if gzip_compress:
                gz = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0)
                target = gz
            else:
                gz = None
                target = raw
            try:
                with tarfile.open(fileobj=target, mode="w", format=tarfile.GNU_FORMAT) as tar:
                    for relative in sorted(files):
                        name = safe_relative_path(relative).as_posix()
                        data = files[relative]
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        info.mtime = 0
                        info.mode = modes.get(relative, 0o644)
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        info.type = tarfile.REGTYPE
                        tar.addfile(info, io.BytesIO(data))
            finally:
                if gz is not None:
                    gz.close()
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def write_archive(
    files: dict[str, bytes],
    output: Path | str,
    *,
    archive_format: str,
    modes: dict[str, int] | None = None,
    overwrite: bool = False,
) -> dict:
    """Write a deterministic zip/tar/tar.gz archive from relative file bytes."""
    output = Path(output)
    if archive_format not in ARCHIVE_FORMATS:
        raise ValueError("Archive format must be zip, tar, tar.gz or tgz")
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    modes = modes or {}
    for relative in files:
        safe_relative_path(relative)
    if archive_format == "zip":
        _deterministic_zip(files, output, modes)
    else:
        _deterministic_tar(
            files, output, modes, gzip_compress=archive_format in ("tar.gz", "tgz")
        )
    return {
        "path": str(output),
        "format": archive_format,
        "size": output.stat().st_size,
        "sha256": sha256_file(output),
        "files": len(files),
    }


def _archive_member_path(name: str) -> PurePosixPath:
    normalized = name.replace("\\", "/")
    if normalized.endswith("/"):
        normalized = normalized[:-1]
    return safe_relative_path(normalized)


def extract_archive(
    archive: Path | str,
    destination: Path | str,
    *,
    overwrite: bool = False,
    max_files: int = 20000,
    max_bytes: int = 2_000_000_000,
) -> dict:
    """Safely extract a zip/tar archive without traversal or special members."""
    archive = Path(archive)
    destination = Path(destination)
    if not archive.is_file():
        raise FileNotFoundError(f"Archive not found: {archive}")
    suffix = archive.name.lower()
    if suffix.endswith(".zip") or zipfile.is_zipfile(archive):
        kind = "zip"
    elif suffix.endswith((".tar", ".tar.gz", ".tgz")):
        kind = "tar"
    elif tarfile.is_tarfile(archive):
        kind = "tar"
    else:
        raise ValueError(
            f"Unsupported archive format: {archive.name}. Use zip, tar or tar.gz"
        )
    if destination.exists():
        if destination.is_file():
            raise IsADirectoryError(f"Destination is a file: {destination}")
        if any(destination.iterdir()) and not overwrite:
            raise FileExistsError(f"Destination is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    seen: set[str] = set()
    total_files = 0
    total_bytes = 0
    extracted: list[dict] = []

    def write_file(relative: str, reader, size: int, mode: int) -> None:
        nonlocal total_files, total_bytes
        target = resolve_within(root, relative)
        if relative in seen:
            raise ValueError(f"Duplicate archive member: {relative}")
        seen.add(relative)
        total_files += 1
        if total_files > max_files:
            raise ValueError("Archive exceeds the configured member limit")
        total_bytes += size
        if total_bytes > max_bytes:
            raise ValueError("Archive exceeds the configured size limit")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not overwrite:
            raise FileExistsError(f"Refusing to overwrite {relative}")
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            temporary = Path(temp.name)
            try:
                shutil.copyfileobj(reader, temp, length=1024 * 1024)
            except BaseException:
                temp.close()
                temporary.unlink(missing_ok=True)
                raise
        os.replace(temporary, target)
        if os.name == "posix":
            os.chmod(target, mode & 0o755)
        extracted.append({"path": relative, "size": target.stat().st_size})

    if kind == "zip":
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                normalized = info.filename.replace("\\", "/")
                if info.is_dir() or normalized.endswith("/"):
                    _archive_member_path(normalized)
                    continue
                relative = _archive_member_path(normalized).as_posix()
                mode_bits = info.external_attr >> 16
                if mode_bits & 0o170000 == 0o120000:
                    raise ValueError(f"Archive contains a symbolic link: {relative}")
                if info.flag_bits & 0x1:
                    raise ValueError(f"Encrypted archive member is unsupported: {relative}")
                with bundle.open(info, "r") as reader:
                    write_file(relative, reader, info.file_size, mode_bits or 0o644)
    else:
        with tarfile.open(archive, "r:*") as bundle:
            for member in bundle.getmembers():
                if member.isdir():
                    _archive_member_path(member.name)
                    continue
                if member.issym() or member.islnk():
                    raise ValueError(f"Archive contains a link: {member.name}")
                if not member.isfile():
                    raise ValueError(f"Unsupported archive member type: {member.name}")
                relative = _archive_member_path(member.name).as_posix()
                reader = bundle.extractfile(member)
                if reader is None:
                    raise ValueError(f"Unable to read archive member: {member.name}")
                with reader:
                    write_file(relative, reader, member.size, member.mode or 0o644)
    return {
        "archive": str(archive),
        "format": kind,
        "destination": str(destination),
        "files": extracted,
        "count": len(extracted),
    }


def _update(record, **fields):
    values = {name: getattr(record, name) for name in type(record).model_fields}
    return type(record).model_validate({**values, **fields})


def _copy_file(source: Path, destination: Path) -> tuple[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.is_symlink() or not destination.is_file():
            raise ValueError(f"Refusing to overwrite non-regular bundle file: {destination}")
        return sha256_file(destination), destination.stat().st_size
    with source.open("rb") as reader, tempfile.NamedTemporaryFile(
        dir=destination.parent, delete=False
    ) as temp:
        temporary = Path(temp.name)
        try:
            shutil.copyfileobj(reader, temp, length=1024 * 1024)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    os.replace(temporary, destination)
    return sha256_file(destination), destination.stat().st_size


def _content_path(prefix: str, digest: str, suffix: str) -> str:
    return f"{prefix}/sha256/{digest[:2]}/{digest}{suffix}"


def _relink_path_value(
    value: str,
    base_root: Path,
    mappings: list[tuple[Path, Path]],
    *,
    relative: bool,
) -> dict:
    raw = Path(value)
    original = raw if raw.is_absolute() else base_root / raw
    resolved = original.resolve(strict=False)
    mapped: Path | None = None
    matched = None
    for old, new in mappings:
        if resolved == old or resolved.is_relative_to(old):
            tail = resolved.relative_to(old)
            mapped = (new / tail).resolve(strict=False)
            matched = {"old": str(old), "new": str(new)}
            break
    target = mapped if mapped is not None else resolved
    exists = target.is_file()
    digest = sha256_file(target) if exists else None
    if relative:
        try:
            relative_target = target.relative_to(base_root.resolve())
            new_value = relative_target.as_posix()
        except ValueError:
            new_value = str(target)
    else:
        new_value = str(target)
    return {
        "original": value,
        "resolved": str(resolved),
        "mapped": mapped is not None,
        "mapping": matched,
        "target": str(target),
        "new_value": new_value,
        "online": exists,
        "sha256": digest,
        "size": target.stat().st_size if exists else None,
    }


def _normalize_mappings(mappings) -> list[tuple[Path, Path]]:
    items = []
    if mappings is None:
        return []
    if isinstance(mappings, dict):
        source = mappings.items()
    else:
        source = []
        for entry in mappings:
            if isinstance(entry, dict):
                source.append((entry["old"], entry["new"]))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                source.append((entry[0], entry[1]))
            elif isinstance(entry, str) and "=" in entry:
                old, new = entry.split("=", 1)
                source.append((old, new))
            else:
                raise ValueError("Mappings must be {old: new} or OLD=NEW pairs")
    for old, new in source:
        old_path = Path(str(old)).resolve(strict=False)
        new_path = Path(str(new)).resolve(strict=False)
        items.append((old_path, new_path))
    items.sort(key=lambda pair: (-len(pair[0].parts), str(pair[0]), str(pair[1])))
    return items


def relink_project(
    project: Project,
    root: Path | str,
    mappings,
    *,
    relative: bool = True,
) -> tuple[Project, dict]:
    """Rewrite asset and resource paths through old/new root mappings.

    Missing and changed files are reported without raising so callers can
    inspect a moved-machine recovery. `relative=True` expresses paths under
    `root` relatively and leaves external paths absolute.
    """
    root = Path(root).resolve()
    normalized = _normalize_mappings(mappings)
    assets = []
    asset_reports = []
    missing: list[dict] = []
    changed: list[dict] = []
    relinked: list[dict] = []
    unmapped: list[dict] = []
    for asset in project.assets:
        if asset.kind in ("solid", "card") or not asset.path:
            assets.append(asset)
            asset_reports.append(
                {
                    "asset": asset.id,
                    "kind": asset.kind,
                    "status": "embedded",
                    "path": asset.path,
                    "online": True,
                    "match": True,
                }
            )
            continue
        info = _relink_path_value(asset.path, root, normalized, relative=relative)
        expected = asset.info.fingerprint
        actual = info["sha256"]
        online = info["online"]
        match = bool(online and (expected is None or expected == actual))
        entry = {
            "asset": asset.id,
            "kind": asset.kind,
            "path": asset.path,
            "original_path": asset.path,
            "new_path": info["new_value"],
            "target": info["target"],
            "online": online,
            "mapping": info["mapping"],
            "mapped": info["mapped"],
            "expected_fingerprint": expected,
            "actual_fingerprint": actual,
            "match": match,
            "missing": not online,
            "changed": bool(online and expected is not None and expected != actual),
            "size": info["size"],
        }
        proxy_report = None
        proxy = asset.proxy
        if proxy:
            proxy_info = _relink_path_value(proxy, root, normalized, relative=relative)
            proxy_online = proxy_info["online"]
            proxy_report = {
                "path": proxy,
                "new_path": proxy_info["new_value"],
                "target": proxy_info["target"],
                "online": proxy_online,
                "mapping": proxy_info["mapping"],
                "mapped": proxy_info["mapped"],
                "sha256": proxy_info["sha256"],
                "size": proxy_info["size"],
            }
            entry["proxy"] = proxy_report
            if not proxy_online:
                entry["proxy_missing"] = True
        target_path = Path(info["target"])
        try:
            inside_root = target_path.is_relative_to(root)
        except ValueError:
            inside_root = False
        if not info["mapped"] and not inside_root:
            unmapped.append({"asset": asset.id, "path": asset.path, "target": info["target"]})
        if not online:
            missing.append({"asset": asset.id, "path": asset.path, "target": info["target"]})
        elif expected is not None and actual != expected:
            changed.append(
                {
                    "asset": asset.id,
                    "path": asset.path,
                    "target": info["target"],
                    "expected_fingerprint": expected,
                    "actual_fingerprint": actual,
                }
            )
        new_asset = asset
        if info["new_value"] != asset.path:
            new_asset = _update(asset, path=info["new_value"])
            relinked.append({"asset": asset.id, "old": asset.path, "new": info["new_value"]})
        if proxy_report and proxy_report["mapped"] and proxy_report["new_path"] != proxy:
            new_asset = _update(new_asset, proxy=proxy_report["new_path"])
        assets.append(new_asset)
        asset_reports.append(entry)

    updated_assets = tuple(assets)
    by_asset = {entry["asset"]: entry for entry in asset_reports}
    resource_reports = []

    def rewrite_resource(owner: str, kind: str, value: str | None) -> str | None:
        if not value:
            return value
        info = _relink_path_value(value, root, normalized, relative=relative)
        report = {
            "owner": owner,
            "kind": kind,
            "original": value,
            "new_path": info["new_value"],
            "target": info["target"],
            "online": info["online"],
            "mapping": info["mapping"],
            "mapped": info["mapped"],
            "sha256": info["sha256"],
            "size": info["size"],
        }
        resource_reports.append(report)
        if not info["online"]:
            missing.append({"owner": owner, "kind": kind, "path": value, "target": info["target"]})
        return info["new_value"]

    new_asset_objs = []
    for asset in updated_assets:
        if asset.card and any(line.font_file for line in asset.card.lines):
            lines = []
            for index, line in enumerate(asset.card.lines):
                if line.font_file:
                    value = rewrite_resource(
                        f"asset:{asset.id}:card_line:{index}", "font", line.font_file
                    )
                    line = _update(line, font_file=value)
                lines.append(line)
            asset = _update(asset, card=_update(asset.card, lines=tuple(lines)))
        new_asset_objs.append(asset)
    updated_assets = tuple(new_asset_objs)

    sequences = []
    for seq in project.sequences:
        styles = []
        for style in seq.styles:
            if style.font_file:
                value = rewrite_resource(f"sequence:{seq.id}:style:{style.name}", "font", style.font_file)
                style = _update(style, font_file=value)
            styles.append(style)
        tracks = []
        for track in seq.tracks:
            clips = []
            for clip in track.clips:
                if clip.picture.grade.lut:
                    value = rewrite_resource(
                        f"sequence:{seq.id}:clip:{clip.id}:lut", "lut", clip.picture.grade.lut
                    )
                    clip = _update(
                        clip,
                        picture=_update(
                            clip.picture, grade=_update(clip.picture.grade, lut=value)
                        ),
                    )
                clips.append(clip)
            tracks.append(_update(track, clips=tuple(clips)))
        sequences.append(
            _update(seq, styles=tuple(styles), tracks=tuple(tracks))
        )
    updated = _update(project, assets=updated_assets, sequences=tuple(sequences))
    # `_update` revalidates, so the relinked project is safe for persisted use.
    report = {
        "format": "openscissors.relink/1",
        "root": str(root),
        "relative": relative,
        "mappings": [{"old": str(old), "new": str(new)} for old, new in normalized],
        "assets": asset_reports,
        "resources": resource_reports,
        "missing": missing,
        "changed": changed,
        "relinked": relinked,
        "unmapped": unmapped,
        "ok": not missing and not changed,
        "asset_map": by_asset,
    }
    return updated, report


def _load_document(path: Path) -> Document:
    return Document.model_validate_json(path.read_bytes())


def _write_document(document: Document, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write((document.model_dump_json(indent=2) + "\n").encode("utf8"))
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _selection_payload(
    project: Project, seq: Sequence, window: FrameRange | None
) -> dict:
    payload = {
        "format": SELECTION_FORMAT,
        "sequence": seq.id,
        "revision": project.revision,
        "fps": str(seq.fps),
        "sample_rate": seq.sample_rate,
        "width": seq.width,
        "height": seq.height,
        "window": window.model_dump() if window is not None else None,
        "sampling": "half-open frames",
    }
    if window is not None:
        payload["window_seconds"] = {
            "start": str(window.start / seq.fps),
            "end": str(window.end / seq.fps),
        }
    return payload


def _resolve_media_source(asset: Asset, root: Path) -> Path:
    raw = Path(asset.path)
    return (raw if raw.is_absolute() else root / raw).resolve(strict=False)


def _resolve_resource(path_value: str, root: Path) -> Path:
    raw = Path(path_value)
    return (raw if raw.is_absolute() else root / raw).resolve(strict=False)


def _asset_resource_paths(project: Project, root: Path) -> list[dict]:
    """Return project-level font and LUT references that delivery should carry."""
    entries = []
    for asset in project.assets:
        if asset.card:
            for index, line in enumerate(asset.card.lines):
                if line.font_file:
                    entries.append(
                        {
                            "owner": f"asset:{asset.id}:card_line:{index}",
                            "kind": "font",
                            "path": line.font_file,
                            "resolved": _resolve_resource(line.font_file, root),
                        }
                    )
    for seq in project.sequences:
        for style in seq.styles:
            if style.font_file:
                entries.append(
                    {
                        "owner": f"sequence:{seq.id}:style:{style.name}",
                        "kind": "font",
                        "path": style.font_file,
                        "resolved": _resolve_resource(style.font_file, root),
                    }
                )
        for track in seq.tracks:
            for clip in track.clips:
                if clip.picture.grade.lut:
                    entries.append(
                        {
                            "owner": f"sequence:{seq.id}:clip:{clip.id}:lut",
                            "kind": "lut",
                            "path": clip.picture.grade.lut,
                            "resolved": _resolve_resource(clip.picture.grade.lut, root),
                        }
                    )
    return entries


def _rewrite_project_resources(project: Project, mapping: dict[str, str]) -> Project:
    if not mapping:
        return project
    assets = []
    for asset in project.assets:
        if asset.card:
            lines = []
            for index, line in enumerate(asset.card.lines):
                key = f"asset:{asset.id}:card_line:{index}"
                if line.font_file and key in mapping:
                    line = _update(line, font_file=mapping[key])
                lines.append(line)
            if any(
                mapping.get(f"asset:{asset.id}:card_line:{index}")
                for index in range(len(asset.card.lines))
            ):
                asset = _update(asset, card=_update(asset.card, lines=tuple(lines)))
        assets.append(asset)
    sequences = []
    for seq in project.sequences:
        styles = []
        for style in seq.styles:
            key = f"sequence:{seq.id}:style:{style.name}"
            if style.font_file and key in mapping:
                style = _update(style, font_file=mapping[key])
            styles.append(style)
        tracks = []
        for track in seq.tracks:
            clips = []
            for clip in track.clips:
                key = f"sequence:{seq.id}:clip:{clip.id}:lut"
                if clip.picture.grade.lut and key in mapping:
                    clip = _update(
                        clip,
                        picture=_update(
                            clip.picture,
                            grade=_update(
                                clip.picture.grade, lut=mapping[key]
                            ),
                        ),
                    )
                clips.append(clip)
            tracks.append(_update(track, clips=tuple(clips)))
        sequences.append(_update(seq, styles=tuple(styles), tracks=tuple(tracks)))
    return _update(project, assets=tuple(assets), sequences=tuple(sequences))


def _archive_format_for(output: Path, archive: str | None) -> str | None:
    if archive is not None:
        value = archive.lower().lstrip(".")
        if value == "tgz":
            value = "tar.gz"
        if value not in ("zip", "tar", "tar.gz"):
            raise ValueError("archive must be zip, tar or tar.gz")
        return value
    lowered = output.name.lower()
    if lowered.endswith(".zip"):
        return "zip"
    if lowered.endswith(".tar.gz"):
        return "tar.gz"
    if lowered.endswith(".tgz"):
        return "tar.gz"
    if lowered.endswith(".tar"):
        return "tar"
    return None


def create_delivery(
    project: Project,
    root: Path | str,
    output: Path | str,
    *,
    sequence: str = "main",
    selection: FrameRange | None = None,
    media: str = "copy",
    proxies: bool = False,
    missing_policy: str = "error",
    preview: bool = False,
    preview_renderer=None,
    name: str | None = None,
    archive: str | None = None,
    overwrite: bool = False,
    verify_sources_on_copy: bool = True,
) -> dict:
    """Build a deterministic portable delivery bundle directory or archive."""
    if media not in ("copy", "reference"):
        raise ValueError("media must be 'copy' or 'reference'")
    if missing_policy not in ("error", "stub"):
        raise ValueError("missing_policy must be 'error' or 'stub'")
    root = Path(root).resolve()
    output = Path(output)
    archive_format = _archive_format_for(output, archive)
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and archive_format is None:
        if not output.is_dir():
            raise IsADirectoryError(f"Output is not a directory: {output}")
        if not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
    if not root.is_dir():
        raise ValueError(f"Project root does not exist: {root}")
    if sequence not in {seq.id for seq in project.sequences}:
        raise ValueError(f"Unknown sequence: {sequence}")
    seq = project.sequence(sequence)
    window = None
    if selection is not None:
        window = FrameRange.model_validate(selection)
        if window.end > seq.duration_frames:
            raise ValueError("Selection exceeds sequence duration")
    elif seq.duration_frames:
        window = FrameRange(start=0, end=seq.duration_frames)
    if preview and window is None:
        raise ValueError("A preview requires a non-empty project range")

    output.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(dir=output.parent, prefix=".osc-delivery-"))
    try:
        media_entries: list[dict] = []
        resource_entries: list[dict] = []
        offline_stubs: list[dict] = []
        proxies_missing: list[dict] = []
        deduplicated: list[dict] = []
        content_by_digest: dict[str, str] = {}
        rewritten_assets: dict[str, Asset] = {}
        manifest_base = source_manifest(
            project, root, sequence=seq.id, selection=window, name=name
        )
        manifest_entries = {entry["id"]: entry for entry in manifest_base["assets"]}
        checksums: dict[str, str] = {}

        def fail_missing(message: str) -> None:
            if missing_policy == "error":
                raise FileNotFoundError(message)

        for asset in project.assets:
            manifest_entry = manifest_entries.get(asset.id)
            if asset.kind in ("solid", "card"):
                media_entries.append(
                    {
                        "asset": asset.id,
                        "kind": asset.kind,
                        "mode": "embedded",
                        "online": True,
                        "verified": True,
                        "path": None,
                        "source_path": None,
                        "sha256": None,
                        "size": None,
                    }
                )
                if manifest_entry is not None:
                    manifest_entry.update(
                        {
                            "size": None,
                            "resolved_path": None,
                            "bundle_path": None,
                            "delivery_status": "embedded",
                        }
                    )
                continue
            resolved = _resolve_media_source(asset, root)
            online = resolved.is_file()
            actual = sha256_file(resolved) if online else None
            expected = asset.info.fingerprint
            verified = bool(online and (expected is None or expected == actual))
            if online and not verified and verify_sources_on_copy:
                raise ValueError(
                    f"Source fingerprint mismatch for asset {asset.id}: "
                    f"expected {expected}, found {actual}"
                )
            if not online:
                fail_missing(f"Missing media for asset {asset.id}: {resolved}")
                stub_name = f"offline/{_safe_filename(asset.id)}.json"
                stub_payload = {
                    "format": "openscissors.offline-stub/1",
                    "asset": asset.id,
                    "kind": asset.kind,
                    "original_path": asset.path,
                    "resolved_path": str(resolved),
                    "expected_fingerprint": expected,
                    "duration": str(asset.duration) if asset.duration is not None else None,
                    "streams": list(asset.streams),
                    "proxy": asset.proxy,
                }
                stub_path = temp_dir / stub_name
                stub_path.parent.mkdir(parents=True, exist_ok=True)
                stub_path.write_text(json_text(stub_payload), encoding="utf8")
                checksums[stub_name] = sha256_file(stub_path)
                offline_stubs.append({"asset": asset.id, "descriptor": stub_name, "path": asset.path})
                media_entries.append(
                    {
                        "asset": asset.id,
                        "kind": asset.kind,
                        "mode": "offline-stub",
                        "online": False,
                        "verified": False,
                        "stub": True,
                        "descriptor": stub_name,
                        "path": None,
                        "source_path": str(resolved),
                        "original_path": asset.path,
                        "expected_fingerprint": expected,
                        "sha256": None,
                        "size": None,
                        "duration": str(asset.duration) if asset.duration is not None else None,
                        "streams": list(asset.streams),
                    }
                )
                if manifest_entry is not None:
                    manifest_entry.update(
                        {
                            "size": None,
                            "resolved_path": str(resolved),
                            "bundle_path": None,
                            "delivery_status": "offline-stub",
                            "stub": stub_name,
                        }
                    )
                rewritten_assets[asset.id] = asset
                continue

            proxy_report = None
            new_proxy = asset.proxy
            if proxies and asset.proxy:
                proxy_source = _resolve_resource(asset.proxy, root)
                if proxy_source.is_file():
                    proxy_digest = sha256_file(proxy_source)
                    proxy_size = proxy_source.stat().st_size
                    proxy_relative = None
                    if media == "copy":
                        proxy_relative = content_by_digest.get(proxy_digest)
                        if proxy_relative is None:
                            proxy_relative = _content_path(
                                "proxies", proxy_digest, _safe_suffix(proxy_source)
                            )
                            if not (temp_dir / proxy_relative).exists():
                                _copy_file(proxy_source, temp_dir / proxy_relative)
                                checksums[proxy_relative] = sha256_file(
                                    temp_dir / proxy_relative
                                )
                            content_by_digest[proxy_digest] = proxy_relative
                        new_proxy = proxy_relative
                    proxy_report = {
                        "source_path": str(proxy_source),
                        "status": "copied" if media == "copy" else "reference",
                        "path": proxy_relative if media == "copy" else str(proxy_source),
                        "sha256": proxy_digest,
                        "size": proxy_size,
                    }
                else:
                    proxies_missing.append(
                        {"asset": asset.id, "path": asset.proxy, "resolved": str(proxy_source)}
                    )
                    proxy_report = {
                        "source_path": str(proxy_source),
                        "status": "missing",
                        "path": asset.proxy,
                        "sha256": None,
                        "size": None,
                    }
                    # Keep the resolved location so a later moved-machine
                    # relink can apply root mappings to the missing proxy.
                    new_proxy = str(proxy_source)
            if media == "copy":
                bundle_relative = content_by_digest.get(actual)
                if bundle_relative is None:
                    bundle_relative = _content_path(
                        "media", actual, _safe_suffix(resolved)
                    )
                    if not (temp_dir / bundle_relative).exists():
                        copied_digest, copied_size = _copy_file(
                            resolved, temp_dir / bundle_relative
                        )
                        if copied_digest != actual:
                            raise ValueError(
                                f"Media changed while copying asset {asset.id}"
                            )
                        checksums[bundle_relative] = copied_digest
                    content_by_digest[actual] = bundle_relative
                else:
                    deduplicated.append(
                        {
                            "asset": asset.id,
                            "digest": actual,
                            "path": bundle_relative,
                            "duplicate_of": next(
                                (
                                    item["asset"]
                                    for item in media_entries
                                    if item.get("path") == bundle_relative
                                ),
                                None,
                            ),
                        }
                    )
                rewritten_assets[asset.id] = _update(
                    asset, path=bundle_relative, proxy=new_proxy
                )
                media_entries.append(
                    {
                        "asset": asset.id,
                        "kind": asset.kind,
                        "mode": "copy",
                        "online": True,
                        "verified": True,
                        "verified_against_expected": verified,
                        "path": bundle_relative,
                        "source_path": str(resolved),
                        "original_path": asset.path,
                        "expected_fingerprint": expected,
                        "sha256": actual,
                        "size": resolved.stat().st_size,
                        "duration": str(asset.duration) if asset.duration is not None else None,
                        "streams": list(asset.streams),
                        "proxy": proxy_report,
                    }
                )
                if manifest_entry is not None:
                    manifest_entry.update(
                        {
                            "size": resolved.stat().st_size,
                            "resolved_path": str(resolved),
                            "bundle_path": bundle_relative,
                            "delivery_status": "copied",
                            "proxy": proxy_report,
                        }
                    )
            else:
                reference_proxy = new_proxy
                if proxy_report:
                    reference_proxy = (
                        str(proxy_report["source_path"])
                        if proxy_report["status"] == "missing"
                        else str(proxy_report["path"])
                    )
                rewritten_assets[asset.id] = _update(
                    asset,
                    path=str(resolved),
                    proxy=reference_proxy,
                )
                media_entries.append(
                    {
                        "asset": asset.id,
                        "kind": asset.kind,
                        "mode": "reference",
                        "online": True,
                        "verified": True,
                        "verified_against_expected": verified,
                        "path": str(resolved),
                        "source_path": str(resolved),
                        "original_path": asset.path,
                        "expected_fingerprint": expected,
                        "sha256": actual,
                        "size": resolved.stat().st_size,
                        "duration": str(asset.duration) if asset.duration is not None else None,
                        "streams": list(asset.streams),
                        "proxy": proxy_report,
                    }
                )
                if manifest_entry is not None:
                    manifest_entry.update(
                        {
                            "size": resolved.stat().st_size,
                            "resolved_path": str(resolved),
                            "bundle_path": None,
                            "delivery_status": "reference",
                            "proxy": proxy_report,
                        }
                    )

        project_assets = tuple(
            rewritten_assets.get(asset.id, asset) for asset in project.assets
        )
        rewritten_project = _update(project, assets=project_assets)

        # Copy project-level font and LUT resources in copy mode.
        resource_map: dict[str, str] = {}
        for entry in _asset_resource_paths(rewritten_project, root):
            source: Path = entry["resolved"]
            online = source.is_file()
            if not online:
                fail_missing(
                    f"Missing {entry['kind']} resource for {entry['owner']}: {source}"
                )
                resource_map[entry["owner"]] = str(source)
                resource_entries.append(
                    {
                        "owner": entry["owner"],
                        "kind": entry["kind"],
                        "original_path": entry["path"],
                        "resolved_path": str(source),
                        "online": False,
                        "status": "missing",
                    }
                )
                continue
            digest = sha256_file(source)
            if media == "copy":
                relative = content_by_digest.get(digest)
                prefix = "media" if relative and relative.startswith("media/") else "resources"
                if relative is None or prefix == "resources":
                    relative = _content_path("resources", digest, _safe_suffix(source))
                    if not (temp_dir / relative).exists():
                        _copy_file(source, temp_dir / relative)
                        checksums[relative] = sha256_file(temp_dir / relative)
                    content_by_digest[digest] = relative
                resource_map[entry["owner"]] = relative
                resource_entries.append(
                    {
                        "owner": entry["owner"],
                        "kind": entry["kind"],
                        "original_path": entry["path"],
                        "resolved_path": str(source),
                        "bundle_path": relative,
                        "sha256": digest,
                        "size": source.stat().st_size,
                        "online": True,
                        "status": "copied",
                    }
                )
            else:
                resource_map[entry["owner"]] = str(source)
                resource_entries.append(
                    {
                        "owner": entry["owner"],
                        "kind": entry["kind"],
                        "original_path": entry["path"],
                        "resolved_path": str(source),
                        "bundle_path": None,
                        "sha256": digest,
                        "size": source.stat().st_size,
                        "online": True,
                        "status": "reference",
                    }
                )
        rewritten_project = _rewrite_project_resources(
            rewritten_project, resource_map
        )

        # Write the portable project document (no undo history or branches).
        document = Document(current=rewritten_project)
        project_path = temp_dir / "project.osc.json"
        project_path.write_text(
            document.model_dump_json(indent=2) + "\n", encoding="utf8"
        )
        checksums["project.osc.json"] = sha256_file(project_path)

        selection_payload = _selection_payload(rewritten_project, seq, window)
        selection_path = temp_dir / "selection.json"
        selection_path.write_text(json_text(selection_payload), encoding="utf8")
        checksums["selection.json"] = sha256_file(selection_path)

        preview_report = None
        if preview:
            preview_name = "reference.mp4"
            preview_path = temp_dir / preview_name
            if preview_renderer is not None:
                preview_renderer(
                    project,
                    seq.id,
                    preview_path,
                    root=root,
                    window=window,
                    preview=True,
                )
            else:
                from .media import render as render_media

                render_media(
                    project,
                    seq.id,
                    preview_path,
                    root=root,
                    window=window,
                    preview=True,
                    overwrite=False,
                )
            if not preview_path.is_file():
                raise ValueError("Preview renderer did not produce reference.mp4")
            digest = sha256_file(preview_path)
            checksums[preview_name] = digest
            preview_report = {
                "format": PREVIEW_FORMAT,
                "file": preview_name,
                "sequence": seq.id,
                "revision": project.revision,
                "window": window.model_dump(),
                "frames": window.length,
                "fps": str(seq.fps),
                "sha256": digest,
                "size": preview_path.stat().st_size,
            }
            preview_meta_path = temp_dir / "preview.json"
            preview_meta_path.write_text(json_text(preview_report), encoding="utf8")
            checksums["preview.json"] = sha256_file(preview_meta_path)

        sources_path = temp_dir / "sources.manifest.json"
        sources_path.write_text(json_text(manifest_base), encoding="utf8")
        checksums["sources.manifest.json"] = sha256_file(sources_path)

        payload_files = [
            {
                "path": relative,
                "size": (temp_dir / relative).stat().st_size,
                "sha256": checksums[relative],
            }
            for relative in sorted(checksums)
        ]
        manifest = {
            "format": DELIVERY_FORMAT,
            "name": name or seq.id,
            "sequence": seq.id,
            "revision": project.revision,
            "clock": {
                "fps": str(seq.fps),
                "sample_rate": seq.sample_rate,
                "width": seq.width,
                "height": seq.height,
                "duration_frames": seq.duration_frames,
            },
            "modes": {
                "media": media,
                "proxies": bool(proxies),
                "missing_policy": missing_policy,
            },
            "project": "project.osc.json",
            "selection_file": "selection.json",
            "sources_manifest": "sources.manifest.json",
            "preview": "preview.json" if preview_report is not None else None,
            "media": media_entries,
            "resources": resource_entries,
            "offline_stubs": offline_stubs,
            "proxies_missing": proxies_missing,
            "deduplicated": deduplicated,
            "files": payload_files,
            "checksums": "checksums.sha256",
        }
        delivery_path = temp_dir / "delivery.json"
        delivery_path.write_text(json_text(manifest), encoding="utf8")
        all_checksum_paths = sorted([*checksums, "delivery.json"])
        lines = []
        for relative in all_checksum_paths:
            digest = (
                checksums[relative]
                if relative in checksums
                else sha256_file(delivery_path)
            )
            lines.append(f"{digest}  {relative}")
        (temp_dir / "checksums.sha256").write_text(
            "\n".join(lines) + "\n", encoding="utf8"
        )

        archive_report = None
        if archive_format is not None:
            files = {
                path.relative_to(temp_dir).as_posix(): path.read_bytes()
                for path in sorted(temp_dir.rglob("*"))
                if path.is_file()
            }
            modes = {"checksums.sha256": 0o644}
            path = output
            if path.exists() and overwrite and path.is_dir():
                raise IsADirectoryError(f"Output is a directory: {path}")
            archive_report = write_archive(
                files,
                path,
                archive_format=archive_format,
                modes=modes,
                overwrite=overwrite,
            )
            destination = str(path)
            result_format = archive_format
        else:
            if output.exists() and overwrite:
                backup = Path(
                    tempfile.mkdtemp(dir=output.parent, prefix=".osc-delivery-old-")
                )
                backup.rmdir()
                os.replace(output, backup)
                try:
                    os.replace(temp_dir, output)
                except BaseException:
                    os.replace(backup, output)
                    raise
                shutil.rmtree(backup, ignore_errors=True)
            else:
                os.replace(temp_dir, output)
            temp_dir = None  # Ownership moved to output.
            destination = str(output)
            result_format = "directory"
        return {
            "format": DELIVERY_FORMAT,
            "output": destination,
            "bundle_format": result_format,
            "archive": archive_report,
            "name": manifest["name"],
            "sequence": seq.id,
            "revision": project.revision,
            "selection": selection_payload,
            "project": manifest["project"],
            "delivery": manifest,
            "media": media_entries,
            "resources": resource_entries,
            "offline_stubs": offline_stubs,
            "proxies_missing": proxies_missing,
            "deduplicated": deduplicated,
            "preview": preview_report,
            "files": payload_files,
            "sha256": (
                archive_report["sha256"]
                if archive_report
                else sha256_file(output / "delivery.json")
            ),
        }
    finally:
        if temp_dir is not None and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


@contextmanager
def _materialized_bundle(path: Path):
    """Yield a filesystem directory for a bundle directory or supported archive."""
    path = Path(path)
    if path.is_dir():
        yield path, None
        return
    if path.is_file():
        with tempfile.TemporaryDirectory(prefix="osc-bundle-") as tmp:
            extraction = extract_archive(path, tmp)
            root = Path(tmp)
            entries = list(root.iterdir())
            if len(entries) == 1 and entries[0].is_dir() and not (root / "delivery.json").exists():
                root = entries[0]
            yield root, extraction
            return
    raise FileNotFoundError(f"Delivery bundle not found: {path}")


def verify_delivery(
    bundle: Path | str,
    *,
    check_unlisted: bool = True,
) -> dict:
    """Verify file checksums, media fingerprints, proxies and manifest consistency."""
    bundle = Path(bundle)
    with _materialized_bundle(bundle) as (root, extraction):
        delivery_path = root / "delivery.json"
        if not delivery_path.is_file():
            raise ValueError("Bundle is missing delivery.json")
        manifest = json.loads(delivery_path.read_text(encoding="utf8"))
        if manifest.get("format") != DELIVERY_FORMAT:
            raise ValueError("Unsupported delivery bundle format")
        files_state = {"total": 0, "verified": 0, "missing": [], "mismatched": [], "unexpected": []}
        expected_files = {}
        for entry in manifest.get("files", []):
            relative = safe_relative_path(entry["path"]).as_posix()
            expected_files[relative] = entry
        for relative in sorted(expected_files):
            entry = expected_files[relative]
            files_state["total"] += 1
            target = resolve_within(root, relative)
            if not target.is_file():
                files_state["missing"].append(relative)
                continue
            actual = sha256_file(target)
            size = target.stat().st_size
            if actual != entry.get("sha256") or size != entry.get("size"):
                files_state["mismatched"].append(
                    {
                        "path": relative,
                        "expected_sha256": entry.get("sha256"),
                        "actual_sha256": actual,
                        "expected_size": entry.get("size"),
                        "actual_size": size,
                    }
                )
                continue
            files_state["verified"] += 1

        checksum_path = root / manifest.get("checksums", "checksums.sha256")
        checksum_state = {"present": checksum_path.is_file(), "ok": True, "entries": 0, "problems": []}
        if checksum_path.is_file():
            recorded = {}
            for line in checksum_path.read_text(encoding="utf8").splitlines():
                if not line.strip():
                    continue
                digest, separator, relative = line.partition("  ")
                if not separator or len(digest) != 64:
                    checksum_state["ok"] = False
                    checksum_state["problems"].append(f"Malformed checksum line: {line[:80]}")
                    continue
                try:
                    key = safe_relative_path(relative).as_posix()
                except ValueError as exc:
                    raise ValueError(f"Unsafe checksum path: {relative!r}") from exc
                recorded[key] = digest
            checksum_state["entries"] = len(recorded)
            for relative, digest in sorted(recorded.items()):
                target = resolve_within(root, relative)
                if not target.is_file():
                    checksum_state["ok"] = False
                    checksum_state["problems"].append(f"Missing {relative}")
                    continue
                actual = sha256_file(target)
                if actual != digest:
                    checksum_state["ok"] = False
                    checksum_state["problems"].append(f"Mismatch {relative}")
            for required in ("delivery.json", *expected_files):
                if required not in recorded:
                    checksum_state["ok"] = False
                    checksum_state["problems"].append(f"Unrecorded {required}")

        if check_unlisted and root.is_dir():
            listed = set(expected_files) | {
                "delivery.json",
                checksum_path.relative_to(root).as_posix(),
            }
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(root).as_posix()
                if relative not in listed:
                    files_state["unexpected"].append(relative)

        media_reports = []
        missing_media = []
        changed_media = []
        for entry in manifest.get("media", []):
            item = {
                "asset": entry.get("asset"),
                "kind": entry.get("kind"),
                "mode": entry.get("mode"),
                "expected_fingerprint": entry.get("expected_fingerprint"),
                "online": False,
                "match": False,
                "missing": False,
                "changed": False,
            }
            mode = entry.get("mode")
            if mode == "embedded":
                item.update(online=True, match=True, status="embedded")
            elif mode == "offline-stub":
                descriptor = entry.get("descriptor")
                valid = False
                if descriptor:
                    try:
                        descriptor_path = resolve_within(root, descriptor)
                        parsed = json.loads(descriptor_path.read_text(encoding="utf8"))
                        valid = parsed.get("asset") == entry.get("asset")
                    except (OSError, ValueError):
                        valid = False
                item.update(status="offline-stub", stub_valid=valid, online=False, match=False, missing=True)
                missing_media.append({"asset": entry.get("asset"), "kind": "offline-stub"})
            else:
                path_value = entry.get("path")
                target = None
                if path_value:
                    candidate = Path(path_value)
                    if candidate.is_absolute():
                        target = candidate
                    else:
                        try:
                            target = resolve_within(root, path_value)
                        except ValueError:
                            raise
                online = bool(target and target.is_file())
                actual = sha256_file(target) if online else None
                expected = entry.get("sha256") or entry.get("expected_fingerprint")
                match = bool(online and (expected is None or expected == actual))
                item.update(
                    online=online,
                    match=match,
                    missing=not online,
                    changed=bool(online and expected is not None and actual != expected),
                    path=path_value,
                    actual_fingerprint=actual,
                    size=target.stat().st_size if online else None,
                    status="verified" if match else ("missing" if not online else "changed"),
                )
                if not online:
                    missing_media.append({"asset": entry.get("asset"), "path": path_value})
                elif not match:
                    changed_media.append(
                        {
                            "asset": entry.get("asset"),
                            "path": path_value,
                            "expected_fingerprint": expected,
                            "actual_fingerprint": actual,
                        }
                    )
                proxy = entry.get("proxy")
                if proxy:
                    proxy_path = proxy.get("path")
                    proxy_target = None
                    if proxy_path:
                        candidate = Path(proxy_path)
                        proxy_target = (
                            candidate
                            if candidate.is_absolute()
                            else resolve_within(root, proxy_path)
                        )
                    proxy_online = bool(proxy_target and proxy_target.is_file())
                    proxy_actual = sha256_file(proxy_target) if proxy_online else None
                    proxy_match = bool(
                        proxy_online
                        and (
                            proxy.get("sha256") is None
                            or proxy_actual == proxy.get("sha256")
                        )
                    )
                    item["proxy"] = {
                        "path": proxy_path,
                        "online": proxy_online,
                        "match": proxy_match,
                        "expected_sha256": proxy.get("sha256"),
                        "actual_sha256": proxy_actual,
                    }
                    if proxy.get("status") == "missing" and not proxy_online:
                        item["proxy_missing"] = True
            media_reports.append(item)

        resource_reports = []
        for entry in manifest.get("resources", []):
            item = dict(entry)
            if entry.get("status") == "copied" and entry.get("bundle_path"):
                target = resolve_within(root, entry["bundle_path"])
                online = target.is_file()
                actual = sha256_file(target) if online else None
                item.update(
                    online=online,
                    match=bool(online and actual == entry.get("sha256")),
                    actual_fingerprint=actual,
                    missing=not online,
                )
            elif entry.get("status") == "reference" and entry.get("resolved_path"):
                target = Path(entry["resolved_path"])
                online = target.is_file()
                actual = sha256_file(target) if online else None
                item.update(
                    online=online,
                    match=bool(online and actual == entry.get("sha256")),
                    actual_fingerprint=actual,
                    missing=not online,
                )
            else:
                item.update(online=bool(entry.get("online", False)), match=False, missing=True)
            resource_reports.append(item)

        project_report = {"ok": False}
        document = None
        project = None
        if manifest.get("project") and (root / manifest["project"]).is_file():
            try:
                document = _load_document(root / manifest["project"])
                project = document.current
                project_report = {
                    "ok": True,
                    "revision": project.revision,
                    "assets": len(project.assets),
                    "sequences": len(project.sequences),
                }
            except Exception as exc:  # pragma: no cover - defensive parse report
                project_report = {"ok": False, "error": str(exc)}
        else:
            project_report = {"ok": False, "error": "project document missing"}

        source_verify = None
        sources_path = root / manifest.get("sources_manifest", "sources.manifest.json")
        if project is not None and sources_path.is_file():
            try:
                recorded = json.loads(sources_path.read_text(encoding="utf8"))
                resolved_manifest = json.loads(sources_path.read_text(encoding="utf8"))
                # Verify against the bundle root for copied projects; reference
                # paths are absolute and still resolve correctly.
                source_verify = verify_sources(project, root, resolved_manifest)
                source_verify["manifest_recorded"] = recorded.get("format")
            except ValueError as exc:
                source_verify = {"ok": False, "error": str(exc)}
        elif sources_path.is_file():
            source_verify = {"ok": False, "error": "project could not be loaded"}

        preview_report = None
        if manifest.get("preview"):
            preview_meta_path = root / manifest["preview"]
            if preview_meta_path.is_file():
                preview_meta = json.loads(preview_meta_path.read_text(encoding="utf8"))
                video_path = root / preview_meta.get("file", "reference.mp4")
                online = video_path.is_file()
                actual = sha256_file(video_path) if online else None
                preview_report = {
                    "present": True,
                    "file": preview_meta.get("file", "reference.mp4"),
                    "online": online,
                    "match": bool(online and actual == preview_meta.get("sha256")),
                    "sha256": actual,
                    "metadata": preview_meta,
                }
            else:
                preview_report = {"present": False, "online": False, "match": False}

        checks_ok = (
            not files_state["missing"]
            and not files_state["mismatched"]
            and not files_state["unexpected"]
            and checksum_state["ok"]
            and not missing_media
            and not changed_media
            and all(entry.get("match") for entry in media_reports)
            and all(entry.get("match") for entry in resource_reports)
            and bool(project_report.get("ok"))
            and (source_verify is None or bool(source_verify.get("ok")))
            and (preview_report is None or bool(preview_report.get("match")))
            and not any(
                entry.get("proxy_missing") and entry.get("mode") == "copy"
                for entry in media_reports
            )
        )
        return {
            "ok": bool(checks_ok),
            "format": manifest.get("format"),
            "bundle": str(bundle),
            "name": manifest.get("name"),
            "sequence": manifest.get("sequence"),
            "revision": manifest.get("revision"),
            "modes": manifest.get("modes"),
            "files": files_state,
            "checksums": checksum_state,
            "project": project_report,
            "sources_manifest": source_verify,
            "media": media_reports,
            "resources": resource_reports,
            "missing_media": missing_media,
            "changed_media": changed_media,
            "offline_stubs": manifest.get("offline_stubs", []),
            "proxies_missing": manifest.get("proxies_missing", []),
            "preview": preview_report,
            "archive": extraction,
        }


def relink_delivery(
    bundle: Path | str,
    mappings,
    *,
    write: bool = True,
    relative: bool = True,
    copy: bool = False,
    require_online: bool = False,
) -> dict:
    """Relink a directory bundle's project through old/new root mappings."""
    bundle = Path(bundle)
    if not bundle.is_dir():
        raise ValueError(
            "Extract the delivery archive before relinking; use extract_archive first"
        )
    root = bundle.resolve()
    delivery_path = root / "delivery.json"
    if not delivery_path.is_file():
        raise ValueError("Bundle is missing delivery.json")
    manifest = json.loads(delivery_path.read_text(encoding="utf8"))
    if manifest.get("format") != DELIVERY_FORMAT:
        raise ValueError("Unsupported delivery bundle format")
    project_name = manifest.get("project", "project.osc.json")
    project_path = resolve_within(root, project_name)
    document = _load_document(project_path)
    project = document.current
    # Recover recorded source fingerprints from the bundle's source manifest
    # so a moved-machine relink detects changed media even when the project
    # asset itself did not store a fingerprint.
    known_fingerprints: dict[str, str] = {}
    sources_path = root / manifest.get("sources_manifest", "sources.manifest.json")
    if sources_path.is_file():
        try:
            recorded_sources = json.loads(sources_path.read_text(encoding="utf8"))
            for entry in recorded_sources.get("assets", []):
                asset_id, digest = entry.get("id"), entry.get("fingerprint")
                if isinstance(asset_id, str) and isinstance(digest, str) and len(digest) == 64:
                    known_fingerprints[asset_id] = digest
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    for entry in manifest.get("media", []):
        asset_id, digest = entry.get("asset"), entry.get("sha256")
        if isinstance(asset_id, str) and isinstance(digest, str) and len(digest) == 64:
            known_fingerprints.setdefault(asset_id, digest)
    if known_fingerprints:
        backfilled_assets = []
        for asset in project.assets:
            digest = known_fingerprints.get(asset.id)
            if asset.info.fingerprint is None and digest is not None:
                asset = _update(
                    asset, info=_update(asset.info, fingerprint=digest)
                )
            backfilled_assets.append(asset)
        project = _update(project, assets=tuple(backfilled_assets))
    updated, report = relink_project(project, root, mappings, relative=relative)

    # Refresh delivery media/resource records so verification reflects the
    # relinked locations while retaining expected fingerprints for change
    # detection.
    asset_reports = {entry["asset"]: entry for entry in report.get("assets", [])}
    for media_entry in manifest.get("media", []):
        info = asset_reports.get(media_entry.get("asset"))
        if not info or info.get("kind") in ("solid", "card"):
            continue
        if media_entry.get("mode") == "reference":
            media_entry["path"] = info["new_path"]
            media_entry["source_path"] = info["new_path"]
            media_entry["online"] = bool(info.get("online"))
            media_entry["verified"] = bool(info.get("match"))
            proxy_info = info.get("proxy")
            if proxy_info and isinstance(media_entry.get("proxy"), dict):
                media_entry["proxy"]["path"] = proxy_info["new_path"]
                media_entry["proxy"]["source_path"] = proxy_info["new_path"]
                media_entry["proxy"]["online"] = bool(proxy_info.get("online"))
                media_entry["proxy"]["verified"] = bool(
                    proxy_info.get("online")
                    and (
                        media_entry["proxy"].get("sha256") is None
                        or proxy_info.get("sha256") == media_entry["proxy"].get("sha256")
                    )
                )
    resource_reports = {
        (entry.get("owner"), entry.get("kind")): entry
        for entry in report.get("resources", [])
    }
    for resource_entry in manifest.get("resources", []):
        if resource_entry.get("status") != "reference":
            continue
        info = resource_reports.get(
            (resource_entry.get("owner"), resource_entry.get("kind"))
        )
        if info:
            resource_entry["resolved_path"] = info["target"]
            resource_entry["online"] = bool(info.get("online"))
            resource_entry["verified"] = bool(
                info.get("online")
                and (
                    resource_entry.get("sha256") is None
                    or info.get("sha256") == resource_entry.get("sha256")
                )
            )

    copied_entries = []
    if copy:
        rewritten_assets = []
        media_by_asset = {entry["asset"]: entry for entry in manifest.get("media", [])}
        for asset in updated.assets:
            if asset.kind in ("solid", "card") or not asset.path:
                rewritten_assets.append(asset)
                continue
            candidate = Path(asset.path)
            source = candidate if candidate.is_absolute() else root / candidate
            if not source.is_file():
                rewritten_assets.append(asset)
                continue
            digest = sha256_file(source)
            relative_path = _content_path("media", digest, _safe_suffix(source))
            target = root / relative_path
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                _copy_file(source, target)
            asset = _update(asset, path=relative_path)
            rewritten_assets.append(asset)
            entry = media_by_asset.get(asset.id)
            if entry is not None:
                entry.update(
                    mode="copy",
                    path=relative_path,
                    source_path=str(source.resolve()),
                    sha256=digest,
                    size=target.stat().st_size,
                    online=True,
                    verified=True,
                )
            copied_entries.append(
                {
                    "asset": asset.id,
                    "source": str(source),
                    "path": relative_path,
                    "sha256": digest,
                    "size": target.stat().st_size,
                }
            )
        updated = _update(updated, assets=tuple(rewritten_assets))
        if copied_entries:
            manifest["modes"] = {**manifest.get("modes", {}), "media": "copy"}
    if require_online and not report["ok"]:
        reasons = [f"missing {item.get('path')}" for item in report["missing"]]
        reasons += [f"changed {item.get('path')}" for item in report["changed"]]
        raise ValueError("Relink failed: " + "; ".join(reasons[:8]))
    result = {
        "format": "openscissors.relink-delivery/1",
        "bundle": str(bundle),
        "written": False,
        "copied": copied_entries,
        **report,
    }
    if not write:
        result["project"] = updated.model_dump(mode="json")
        return result
    new_document = _update(document, current=updated)
    _write_document(new_document, project_path)

    # Refresh the source manifest with the resolved paths and bundle status.
    sources_path = root / manifest.get("sources_manifest", "sources.manifest.json")
    if sources_path.is_file():
        sources = json.loads(sources_path.read_text(encoding="utf8"))
        by_asset = {entry["asset"]: entry for entry in report["assets"]}
        for entry in sources.get("assets", []):
            info = by_asset.get(entry.get("id"))
            if not info:
                continue
            entry["resolved_path"] = info.get("target")
            entry["bundle_path"] = (
                info.get("new_path")
                if not Path(info.get("new_path", "")).is_absolute()
                else None
            )
            entry["size"] = info.get("size")
            if info.get("online"):
                entry["online"] = True
                entry["fingerprint"] = info.get("actual_fingerprint")
                entry["verified"] = bool(info.get("match"))
            else:
                entry["online"] = False
                entry["verified"] = False
        sources["verified"] = all(
            entry.get("verified") for entry in sources.get("assets", [])
        )
        if copy and copied_entries:
            copied_by_asset = {item["asset"]: item for item in copied_entries}
            for entry in sources.get("assets", []):
                copied = copied_by_asset.get(entry.get("id"))
                if copied is not None:
                    entry["bundle_path"] = copied["path"]
                    entry["size"] = copied["size"]
                    entry["verified"] = True
        sources_path.write_text(json_text(sources), encoding="utf8")

    # Recompute bundle file checksums.
    payload = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative in ("delivery.json", "checksums.sha256"):
            continue
        payload[relative] = {
            "path": relative,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    manifest["files"] = list(payload.values())
    if copy and copied_entries:
        existing_media = {entry["asset"]: entry for entry in manifest.get("media", [])}
        for entry in manifest.get("media", []):
            if entry.get("asset") in existing_media and entry.get("mode") == "reference" and any(
                copied["asset"] == entry.get("asset") for copied in copied_entries
            ):
                copied = next(
                    c for c in copied_entries if c["asset"] == entry.get("asset")
                )
                entry.update(
                    mode="copy",
                    path=copied["path"],
                    source_path=copied["source"],
                    sha256=copied["sha256"],
                    size=copied["size"],
                    verified=True,
                )
    delivery_path.write_text(json_text(manifest), encoding="utf8")
    checksum_lines = []
    for relative in sorted([*payload, "delivery.json"]):
        digest = (
            payload[relative]["sha256"]
            if relative in payload
            else sha256_file(delivery_path)
        )
        checksum_lines.append(f"{digest}  {relative}")
    (root / "checksums.sha256").write_text(
        "\n".join(checksum_lines) + "\n", encoding="utf8"
    )
    result["written"] = True
    return result


def add_commands(commands) -> None:
    from .store import Store  # noqa: F401  (documented execute signature uses Store)

    cli = commands.add_parser(
        "delivery", help="Create, verify, extract and relink portable delivery bundles"
    )
    sub = cli.add_subparsers(dest="delivery_action", required=True)
    create = sub.add_parser("create", help="Build a delivery directory or archive")
    create.add_argument("output", type=Path)
    create.add_argument("--sequence", default="main")
    create.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    create.add_argument("--media", choices=["copy", "reference"], default="copy")
    create.add_argument("--proxies", action="store_true")
    create.add_argument("--missing-policy", choices=["error", "stub"], default="error")
    create.add_argument("--preview", action="store_true")
    create.add_argument("--name")
    create.add_argument("--archive", choices=["zip", "tar", "tar.gz"])
    create.add_argument("--overwrite", action="store_true")
    check = sub.add_parser("verify", help="Verify bundle checksums and media fingerprints")
    check.add_argument("bundle", type=Path)
    relink = sub.add_parser("relink", help="Relink a directory bundle with root mappings")
    relink.add_argument("bundle", type=Path)
    relink.add_argument("--map", dest="mappings", action="append", default=[], metavar="OLD=NEW")
    relink.add_argument("--no-write", action="store_true")
    relink.add_argument("--absolute", action="store_true", help="Write absolute paths")
    relink.add_argument("--copy", action="store_true", help="Copy mapped media into the bundle")
    relink.add_argument("--require-online", action="store_true")
    extract = sub.add_parser("extract", help="Safely extract a delivery archive")
    extract.add_argument("archive", type=Path)
    extract.add_argument("destination", type=Path)
    extract.add_argument("--overwrite", action="store_true")


def execute(store, args) -> dict:
    action = getattr(args, "delivery_action", None) or getattr(args, "action", None)
    if action == "create":
        project = store.load()
        selection = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            selection = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        return create_delivery(
            project,
            store.path.parent,
            args.output,
            sequence=args.sequence,
            selection=selection,
            media=args.media,
            proxies=args.proxies,
            missing_policy=args.missing_policy,
            preview=args.preview,
            name=args.name,
            archive=args.archive,
            overwrite=args.overwrite,
        )
    if action == "verify":
        return verify_delivery(args.bundle)
    if action == "relink":
        return relink_delivery(
            args.bundle,
            args.mappings,
            write=not args.no_write,
            relative=not args.absolute,
            copy=args.copy,
            require_online=args.require_online,
        )
    if action == "extract":
        return extract_archive(args.archive, args.destination, overwrite=args.overwrite)
    raise ValueError(f"Unknown delivery action: {action}")
