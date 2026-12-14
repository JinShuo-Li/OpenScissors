"""Explicit, local Remotion authoring. Ordinary project reads never execute JS."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from .edit import AddTrack, Place, Register, UpdateAsset, _change, apply
from .media import probe
from .model import Id, MotionSource
from .store import Store


def initialize(directory: Path):
    template = Path(__file__).with_name("starter")
    directory.mkdir(parents=True, exist_ok=False)
    for name in ("index.tsx", "package.json", "tsconfig.json"):
        shutil.copyfile(template / name, directory / name)
    (directory / "public").mkdir()
    return {
        "directory": str(directory.resolve()),
        "next": ["npm install", "npm run check", "npm run studio"],
    }


def _run(directory, entry, command, args, browser):
    directory = directory.resolve(strict=True)
    node = shutil.which("node")
    cli = directory / "node_modules" / "@remotion" / "cli" / "remotion-cli.js"
    if not node or not cli.is_file():
        raise ValueError("Install Node.js and run npm install in the motion directory")
    script = (directory / entry).resolve(strict=True)
    if not script.is_relative_to(directory):
        raise ValueError("Entry must be inside the motion directory")
    cmd = [node, str(cli), command, str(script), *args]
    if browser:
        cmd.append(f"--browser-executable={Path(browser).resolve(strict=True)}")
    result = subprocess.run(
        cmd,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode:
        raise ValueError("Remotion failed. " + (result.stdout + result.stderr)[-3500:])
    return result.stdout


def bake(
    store: Store,
    directory: Path,
    composition: str,
    asset_id: str,
    *,
    entry="index.tsx",
    props=None,
    sequence="main",
    track=None,
    at="0",
    clip_id=None,
    replace=False,
    opaque=False,
    browser=None,
    expected=None,
):
    """Render a composition once, retain earlier media for undo and publish one revision."""
    project = store.load()
    if expected is not None and project.revision != expected:
        from .store import ConflictError

        raise ConflictError(f"Expected revision {expected}, found {project.revision}")
    TypeAdapter(Id).validate_python(asset_id)
    seq = project.sequence(sequence)
    old = next((a for a in project.assets if a.id == asset_id), None)
    if replace and (not old or not old.motion):
        raise ValueError("Only an existing motion asset can be rebaked")
    if old and not replace:
        raise ValueError("Asset already exists. Use --replace to update a motion asset")
    if track and replace:
        raise ValueError("Replacement preserves existing timeline placement. Omit --track")
    if not track and (clip_id or str(at) != "0"):
        raise ValueError("Placement requires --track")
    start = seq.resolve_time(str(at))
    source = MotionSource(
        directory=str(directory.resolve()),
        entry=entry,
        composition=composition,
        props_json=json.dumps(props or {}, ensure_ascii=False, sort_keys=True, allow_nan=False),
        opaque=opaque,
    )
    root = store.path.parent
    # These are durable media files. The preview cache may be purged independently.
    library = root / "motion-media"
    library.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=library) as tmp:
        params = Path(tmp) / "props.json"
        params.write_text(source.props_json, encoding="utf8")
        output = Path(tmp) / ("video.mp4" if opaque else "overlay.mov")
        flags = (
            ["--codec=h264"]
            if opaque
            else [
                "--codec=prores",
                "--prores-profile=4444",
                "--pixel-format=yuva444p10le",
                "--image-format=png",
                "--muted",
            ]
        )
        _run(
            directory,
            entry,
            "render",
            [composition, str(output), f"--props={params}", *flags, "--log=error"],
            browser,
        )
        asset = probe(asset_id, output)
        if not opaque and not asset.info.alpha:
            raise ValueError("Expected a transparent render")
        path = library / f"{asset.info.fingerprint}{output.suffix}"
        asset = _change(
            asset,
            path=str(path.relative_to(root)),
            motion=source,
            bin=old.bin if old else "Motion",
            tags=old.tags if old else (),
            rating=old.rating if old else 0,
        )
        ops = [UpdateAsset(asset=asset) if old else Register(asset=asset)]
        if track:
            target = next((t for t in seq.tracks if t.id == track), None)
            if target and target.kind != "video":
                raise ValueError("Motion requires a video track")
            if not target:
                ops.append(AddTrack(sequence=sequence, track=track, kind="video"))
            frames = int(asset.duration * seq.fps)
            if not frames:
                raise ValueError("Composition shorter than one sequence frame")
            ops.append(
                Place(
                    sequence=sequence,
                    track=track,
                    clip=dict(
                        id=clip_id or asset_id,
                        asset=asset_id,
                        span=dict(start=start, end=start + frames),
                    ),
                )
            )
        apply(project, *ops)
        try:
            os.link(output, path)
        except FileExistsError:
            if (
                path.is_symlink()
                or probe(asset_id, path).info.fingerprint != asset.info.fingerprint
            ):
                raise ValueError(
                    "Existing motion media does not match its fingerprint"
                ) from None
        updated = store.commit(*ops, expected=project.revision)
    return {"revision": updated.revision, "asset": asset.model_dump(mode="json")}


def add_commands(commands):
    cli = commands.add_parser("motion", help="Create or bake trusted local Remotion projects")
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("init").add_argument("directory", type=Path)
    listing = sub.add_parser("list")
    export = sub.add_parser("bake")
    for cmd in (listing, export):
        cmd.add_argument("directory", type=Path)
        cmd.add_argument("--entry", default="index.tsx")
        cmd.add_argument("--browser", type=Path)
    export.add_argument("composition")
    export.add_argument("asset_id")
    export.add_argument("--props", type=Path)
    export.add_argument("--track")
    export.add_argument("--clip-id")
    export.add_argument("--sequence", default="main")
    export.add_argument("--at", default="0")
    export.add_argument(
        "--opaque",
        action="store_true",
        help="Bake H.264 with embedded sound instead of a silent alpha overlay",
    )
    export.add_argument("--replace", action="store_true")
    export.add_argument("--expected", type=int)


def execute(store, args):
    if args.action == "init":
        return initialize(args.directory)
    if args.action == "list":
        return {
            "compositions": _run(
                args.directory, args.entry, "compositions", ["--quiet"], args.browser
            ).split()
        }
    props = json.loads(args.props.read_bytes()) if args.props else {}
    if not isinstance(props, dict):
        raise ValueError("Expected a JSON props object")
    return bake(
        store,
        args.directory,
        args.composition,
        args.asset_id,
        entry=args.entry,
        props=props,
        sequence=args.sequence,
        track=args.track,
        at=args.at,
        clip_id=args.clip_id,
        replace=args.replace,
        opaque=args.opaque,
        browser=args.browser,
        expected=args.expected,
    )
