"""Reproducible source manifests, portable projects and fingerprint checks."""

import hashlib
import json
from pathlib import Path

from .edit import _change
from .model import Project
from .timing import FrameRange


def _file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _resolved(path: str, root: Path) -> Path:
    raw = Path(path)
    return (raw if raw.is_absolute() else root / raw).resolve()


def source_manifest(
    project: Project,
    root: Path,
    *,
    sequence: str = "main",
    selection: FrameRange | None = None,
    name: str | None = None,
) -> dict:
    """Describe the sources, fingerprints, clock and selected range a cut needs."""
    root = Path(root).resolve()
    entries = []
    for asset in project.assets:
        embedded = asset.kind in ("solid", "card")
        if embedded:
            path = None
            online = True
            actual = None
        else:
            path = _resolved(asset.path, root)
            online = path.is_file()
            actual = _file_digest(path) if online else None
        expected = asset.info.fingerprint
        entries.append(
            {
                "id": asset.id,
                "kind": asset.kind,
                "path": asset.path,
                "duration": str(asset.duration) if asset.duration is not None else None,
                "streams": list(asset.streams),
                "online": online,
                "fingerprint": actual,
                "expected_fingerprint": expected,
                "verified": bool(online and (expected is None or expected == actual)),
            }
        )
    seq = project.sequence(sequence)
    result = {
        "format": "openscissors.manifest/1",
        "revision": project.revision,
        "selection": selection.model_dump() if selection else None,
        "clock": {
            "sequence": seq.id,
            "fps": str(seq.fps),
            "sample_rate": seq.sample_rate,
            "width": seq.width,
            "height": seq.height,
            "duration_frames": seq.duration_frames,
        },
        "assets": entries,
        "verified": all(entry["verified"] for entry in entries),
    }
    if name:
        result["name"] = name
    return result


def portable_project(project: Project, root: Path, output: Path) -> tuple[Project, dict]:
    """Rewrite assets under the output folder as relative paths for relocation.

    Assets outside the output directory stay absolute and are reported as
    external so a deliverable never silently loses track of them.
    """
    root = Path(root).resolve()
    output = Path(output).resolve()
    if not output.is_relative_to(root):
        raise ValueError("A portable project must be written inside the project directory")
    base = output.parent
    base.mkdir(parents=True, exist_ok=True)
    assets = []
    relative = []
    external = []
    embedded = []
    for asset in project.assets:
        if not asset.path:
            updated = asset
            embedded.append({"id": asset.id, "kind": asset.kind})
            assets.append(updated)
            continue
        resolved = _resolved(asset.path, root)
        if resolved.is_relative_to(base):
            rewritten = resolved.relative_to(base).as_posix()
            motion = asset.motion
            if motion is not None:
                directory = _resolved(motion.directory, root)
                if directory.is_relative_to(base):
                    motion = _change(
                        motion, directory=directory.relative_to(base).as_posix()
                    )
            updated = _change(asset, path=rewritten, motion=motion)
            relative.append({"id": asset.id, "path": rewritten})
        else:
            updated = asset
            external.append({"id": asset.id, "path": str(resolved)})
        assets.append(updated)
    return _change(project, assets=tuple(assets)), {
        "output": str(output),
        "revision": project.revision,
        "relative": relative,
        "external": external,
        "embedded": embedded,
    }


def write_project(project: Project, output: Path, *, overwrite: bool = False) -> None:
    output = Path(output)
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    from .store import Document

    document = Document(current=project)
    with output.open("w" if overwrite else "x", encoding="utf8") as handle:
        handle.write(document.model_dump_json(indent=2) + "\n")


def verify(project: Project, root: Path, manifest: dict | None = None) -> dict:
    """Compare live files against a recorded manifest or stored fingerprints."""
    root = Path(root).resolve()
    recorded = {}
    if manifest is not None:
        if manifest.get("format") != "openscissors.manifest/1":
            raise ValueError("Unsupported manifest format")
        recorded = {entry["id"]: entry for entry in manifest.get("assets", [])}
    assets = []
    for asset in project.assets:
        embedded = asset.kind in ("solid", "card")
        if embedded:
            online = True
            actual = None
        else:
            path = _resolved(asset.path, root)
            online = path.is_file()
            actual = _file_digest(path) if online else None
        entry = recorded.get(asset.id)
        if manifest is not None:
            want = entry.get("fingerprint") if entry else None
        else:
            want = asset.info.fingerprint
        match = bool(online and (want is None or want == actual))
        if entry is not None and entry.get("kind", "media") != asset.kind:
            match = False
        record = {
            "id": asset.id,
            "kind": asset.kind,
            "path": asset.path,
            "online": online,
            "expected_fingerprint": want,
            "actual_fingerprint": actual,
            "match": match,
        }
        if manifest is not None:
            if entry is None:
                record["note"] = "asset not listed in manifest"
            else:
                if str(asset.duration) != str(entry.get("duration")):
                    record["duration_changed"] = True
                if not embedded and asset.path != entry.get("path"):
                    record["relocated"] = True
        assets.append(record)
    known = {asset.id for asset in project.assets}
    missing = [
        entry for entry in recorded.values() if entry["id"] not in known
    ] if manifest is not None else []
    return {
        "ok": all(entry["match"] for entry in assets) and not missing,
        "revision": project.revision,
        "assets": assets,
        "missing_from_project": missing,
    }


def record_manifest(manifest: dict, output: Path, *, overwrite: bool = False) -> dict:
    output = Path(output)
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w" if overwrite else "x", encoding="utf8") as handle:
        handle.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    return {"output": str(output), "format": manifest["format"]}
