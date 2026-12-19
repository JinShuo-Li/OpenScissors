"""Local media management. Only edit operations mutate the saved catalog."""

import re
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .edit import Register, UpdateAsset, _change
from .media import _run, probe
from .model import Asset, Project

IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

MEDIA = {
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".mxf",
    ".webm",
    ".m4v",
    ".wav",
    ".flac",
    ".mp3",
    ".m4a",
    ".ogg",
    ".aac",
}


def ingest(folder: Path, *, bin: str = "", tags: tuple[str, ...] = ()) -> list[Register]:
    if not folder.is_dir():
        raise ValueError("Expected a media folder")
    result = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.suffix.lower() in MEDIA | IMAGES:
            name = re.sub(r"[^A-Za-z0-9_]+", "_", str(path.relative_to(folder)))
            asset = probe(name, path)
            result.append(
                Register(
                    asset=_change(
                        asset, bin=bin or str(path.parent.relative_to(folder)), tags=tags
                    )
                )
            )
    if not result:
        raise ValueError("No supported media files found")
    return result


def catalog(project: Project, root: Path, search: str = "") -> dict:
    groups = defaultdict(list)
    items = []
    for a in project.assets:
        if a.info.fingerprint:
            groups[a.info.fingerprint].append(a.id)
        if search.casefold() in " ".join([a.id, a.path, a.bin, *a.tags]).casefold():
            online = (
                True
                if a.kind in ("solid", "card")
                else bool(a.path) and (root / a.path).is_file()
            )
            items.append({**a.model_dump(mode="json"), "online": online})
    return {"items": items, "duplicates": [ids for ids in groups.values() if len(ids) > 1]}


def relink(asset: Asset, path: Path, *, replace: bool = False) -> UpdateAsset:
    new = probe(asset.id, path)
    if (
        not replace
        and asset.info.fingerprint
        and new.info.fingerprint != asset.info.fingerprint
    ):
        raise ValueError("Content changed. Use replace to substitute a different source")
    return UpdateAsset(
        asset=_change(
            new,
            bin=asset.bin,
            tags=asset.tags,
            rating=asset.rating,
            motion=None if replace else asset.motion,
        )
    )


def proxy(asset: Asset, root: Path, height: int = 540) -> UpdateAsset:
    """Retain PTS spacing and the original audio clock. Preview only."""
    if asset.kind != "media":
        raise ValueError("Proxy requires a recorded media asset")
    if "video" not in asset.streams or height < 2 or height % 2:
        raise ValueError("Proxy requires video and an even positive height")
    source = (root / asset.path).resolve(strict=True)
    directory = root / ".osc" / "proxies"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{asset.id}-{asset.info.fingerprint or source.stat().st_mtime_ns}-{height}.mkv"
    target = directory / name
    if not target.exists():
        with TemporaryDirectory(dir=directory) as tmp:
            output = Path(tmp) / "proxy.mkv"
            _run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(source),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-vf",
                    f"scale=-2:min(ih\\,{height})",
                    "-fps_mode",
                    "passthrough",
                    *(
                        ["-c:v", "ffv1", "-pix_fmt", "bgra"]
                        if asset.info.alpha
                        else ["-c:v", "libx264", "-preset", "veryfast"]
                    ),
                    "-g",
                    "12",
                    "-c:a",
                    "pcm_s16le",
                    str(output),
                ]
            )
            output.replace(target)
    return UpdateAsset(asset=_change(asset, proxy=str(target.relative_to(root))))
