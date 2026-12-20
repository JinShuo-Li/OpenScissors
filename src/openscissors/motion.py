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


def _jsonable(value):
    import dataclasses
    from fractions import Fraction

    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _reject_constant(token):
    raise ValueError(f"Non-finite JSON value is not allowed: {token}")


def _load_json_object(path: Path | None, *, label: str = "props") -> dict:
    if path is None:
        return {}
    data = json.loads(path.read_bytes(), parse_constant=_reject_constant)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object for {label}")
    return data


def _parse_prop_override(text: str) -> tuple[str, object]:
    if "=" not in text:
        raise ValueError(f"Expected KEY=JSON for --prop, got: {text}")
    key, raw = text.split("=", 1)
    key = key.strip()
    if not key:
        raise ValueError("Prop override key must not be empty")
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON value for prop {key}: {exc}") from exc
    return key, value


def _scene_props(args) -> dict:
    props = _load_json_object(getattr(args, "props", None))
    for item in getattr(args, "prop", None) or []:
        key, value = _parse_prop_override(item)
        props[key] = value
    return props


def _scene_root(args, scene_path: Path) -> Path:
    root = getattr(args, "root", None)
    return Path(root).resolve() if root is not None else scene_path.resolve().parent


def _scene_report(result) -> dict:
    data = _jsonable(result)
    if isinstance(data, dict):
        data["path"] = str(data.get("path", ""))
    return data


def _scene_load(path: Path):
    from .scene.schema import load_scene

    return load_scene(path)


def _scene_validate(args) -> dict:
    import hashlib

    from .scene.schema import canonical_scene_json, load_scene

    scene = load_scene(args.scene)
    canonical = canonical_scene_json(scene)
    from .scene.schema import iter_layers

    return {
        "valid": True,
        "schema_version": scene.schema_version,
        "id": scene.id,
        "path": str(args.scene.resolve()),
        "digest": hashlib.sha256(canonical.encode("utf8")).hexdigest(),
        "width": scene.width,
        "height": scene.height,
        "fps": str(scene.fps),
        "duration_in_frames": scene.duration_in_frames,
        "layers": len(list(iter_layers(scene.layers))),
        "props": sorted(scene.props),
    }


def _scene_show(args) -> dict:
    from .scene.patch import scene_metadata_report

    scene = _scene_load(args.scene)
    return {
        **scene_metadata_report(scene),
        "path": str(args.scene.resolve()),
        "layers": _jsonable(scene.layers),
    }


def _scene_controls(args) -> dict:
    import hashlib

    from .scene.patch import native_controls
    from .scene.schema import canonical_scene_json

    scene = _scene_load(args.scene)
    canonical = canonical_scene_json(scene)
    return {
        **native_controls(scene),
        "path": str(args.scene.resolve()),
        "digest": hashlib.sha256(canonical.encode("utf8")).hexdigest(),
    }


def _scene_migrate(args) -> dict:
    from .scene.schema import migrate_file

    scene = migrate_file(args.scene, args.output)
    return {
        "migrated": True,
        "schema_version": scene.schema_version,
        "id": scene.id,
        "source": str(args.scene.resolve()),
        "output": str((args.output or args.scene).resolve()),
    }


def _scene_patch(args) -> dict:
    from .scene.patch import patch_scene_file

    assignments: list[tuple[str, object]] = []
    for entry in args.set:
        if "=" not in entry:
            raise ValueError(f"Expected PATH=JSON for --set, got: {entry}")
        path, raw = entry.split("=", 1)
        try:
            value = json.loads(raw, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for patch {path}: {exc}") from exc
        assignments.append((path.strip(), value))
    scene, destination = patch_scene_file(args.scene, assignments, args.output)
    return {
        "patched": True,
        "id": scene.id,
        "paths": [path for path, _ in assignments],
        "output": str(destination.resolve()),
    }


def _scene_preview(args) -> dict:
    import os
    import uuid

    from PIL import Image

    from .scene.render import ScenePreview

    scene = _scene_load(args.scene)
    root = _scene_root(args, args.scene)
    props = _scene_props(args)
    output = args.output.resolve()
    if output.exists() and not args.overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if not output.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {output.parent}")
    if args.frame < 0:
        raise ValueError("Preview frame cannot be negative")
    with ScenePreview(
        scene,
        props=props,
        root=root,
        width=args.width,
        height=args.height,
        transparent=args.transparent,
    ) as preview:
        duration = preview.duration
        frame = args.frame
        if frame >= duration:
            if args.loop:
                frame = frame % duration
            else:
                raise ValueError(
                    f"Preview frame {frame} is outside duration {duration}; pass --loop or a valid frame"
                )
        array = preview.frame(frame)
        width, height, fps = preview.width, preview.height, preview.fps
        warnings = list(preview.warnings)
        temporary = output.parent / f".tmp-{uuid.uuid4().hex}.png"
        try:
            Image.fromarray(array, "RGBA").save(temporary, format="PNG")
            os.replace(temporary, output)
        finally:
            if temporary.exists():
                temporary.unlink()
    return {
        "path": str(output),
        "frame": frame,
        "requested_frame": args.frame,
        "loop": bool(args.loop),
        "width": width,
        "height": height,
        "fps": str(fps),
        "duration_in_frames": duration,
        "props": props,
        "warnings": warnings,
        "bytes": output.stat().st_size,
    }


def _scene_render_command(args, kind: str) -> dict:
    from .scene import render as scene_render

    scene = _scene_load(args.scene)
    root = _scene_root(args, args.scene)
    props = _scene_props(args)
    if kind == "still":
        result = scene_render.render_still(
            scene,
            args.output,
            props=props,
            frame=args.frame,
            root=root,
            width=args.width,
            height=args.height,
            transparent=args.transparent,
            overwrite=args.overwrite,
        )
    elif kind == "frames":
        result = scene_render.render_frames(
            scene,
            args.output,
            props=props,
            start=args.start,
            end=args.end,
            pattern=args.pattern or scene_render.DEFAULT_FRAME_PATTERN,
            root=root,
            width=args.width,
            height=args.height,
            transparent=args.transparent,
            overwrite=args.overwrite,
        )
    elif kind == "overlay":
        result = scene_render.render_overlay(
            scene,
            args.output,
            props=props,
            start=args.start,
            end=args.end,
            root=root,
            width=args.width,
            height=args.height,
            transparent=not args.opaque,
            codec=args.codec,
            with_audio=args.with_audio,
            overwrite=args.overwrite,
        )
    elif kind == "audio":
        result = scene_render.render_audio(
            scene,
            args.output,
            props=props,
            root=root,
            codec=args.codec,
            overwrite=args.overwrite,
        )
    elif kind == "video":
        result = scene_render.render_video(
            scene,
            args.output,
            props=props,
            root=root,
            mux_audio=args.mux_audio,
            preview=args.preview,
            overwrite=args.overwrite,
        )
    else:  # pragma: no cover - parser limits values
        raise ValueError(f"Unknown scene render kind: {kind}")
    return _scene_report(result)


def _scene_compile(args) -> dict:
    from .scene.compile import compile_scene
    from .scene.schema import canonical_scene_json

    scene = _scene_load(args.scene)
    root = _scene_root(args, args.scene)
    props = _scene_props(args)
    compiled = compile_scene(
        scene,
        props=props,
        root=root,
        media_dir=args.media_dir,
        include_visual=True,
        include_audio=not args.no_audio,
    )
    report = compiled.report()
    written = None
    if args.output is not None:
        output = args.output.resolve()
        if output.exists() and not args.overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        payload = {
            "schema_version": 1,
            "scene_digest": __import__("hashlib").sha256(
                canonical_scene_json(scene).encode("utf8")
            ).hexdigest(),
            "project": compiled.project.model_dump(mode="json"),
            "report": report,
        }
        temporary.write_text(
            json.dumps(payload, sort_keys=True, ensure_ascii=False), encoding="utf8"
        )
        os.replace(temporary, output)
        written = str(output)
    return {"report": report, "output": written}


def _scene_chunked(args) -> dict:
    from .scene.deploy import render_scene_chunks

    scene = _scene_load(args.scene)
    root = _scene_root(args, args.scene)
    props = _scene_props(args)
    report = render_scene_chunks(
        scene,
        args.output,
        props=props,
        root=root,
        width=args.width,
        height=args.height,
        transparent=args.transparent,
        start=args.start,
        end=args.end,
        chunk_size=args.chunk_size,
        workers=args.workers,
        retries=args.retries,
        mux_audio=args.mux_audio,
        overwrite=args.overwrite,
        poll_interval=args.poll_interval,
    )
    return _jsonable(report)


def _scene_bundle(args) -> dict:
    from .scene.deploy import bundle_scene

    scene = _scene_load(args.scene)
    root = _scene_root(args, args.scene)
    props = _scene_props(args)
    return _jsonable(
        bundle_scene(scene, args.output, props=props, root=root, overwrite=args.overwrite)
    )


def _scene_list(args) -> dict:
    from .scene.schema import SceneRegistry

    roots = args.roots or [Path(".")]
    registry = SceneRegistry(roots)
    summaries = [_jsonable(item) for item in registry.scan()]
    return {"roots": [str(Path(root).resolve()) for root in roots], "scenes": summaries}


def _execute_scene(args) -> dict:
    action = args.scene_action
    if action == "list":
        return _scene_list(args)
    if action == "show":
        return _scene_show(args)
    if action == "controls":
        return _scene_controls(args)
    if action == "validate":
        return _scene_validate(args)
    if action == "migrate":
        return _scene_migrate(args)
    if action == "patch":
        return _scene_patch(args)
    if action == "preview":
        return _scene_preview(args)
    if action in ("still", "frames", "overlay", "audio", "video"):
        return _scene_render_command(args, action)
    if action == "compile":
        return _scene_compile(args)
    if action == "chunked":
        return _scene_chunked(args)
    if action == "bundle":
        return _scene_bundle(args)
    raise ValueError(f"Unknown scene action: {action}")


def _remotion_inventory(args) -> dict:
    from .scene.remotion import (
        inventory_counts,
        inventory_query,
        inventory_report,
        load_inventory,
    )

    if args.refresh or (
        args.query
        or args.family
        or args.surface
        or args.mode
        or args.status
        or args.search
        or args.claimed is not None
    ):
        if args.refresh:
            load_inventory(refresh=True)
        items = inventory_query(
            family=args.family,
            surface=args.surface,
            execution_mode=args.mode,
            evidence_status=args.status,
            coverage_claimed=args.claimed,
            search=args.search or args.query,
        )
        return {"count": len(items), "counts": inventory_counts(), "items": items}
    report = inventory_report()
    if args.counts:
        return {
            "inventory_id": report["inventory_id"],
            "pinned_release": report["pinned_release"],
            "counts": report["counts"],
        }
    return report


def _remotion_translate(args) -> dict:
    from .scene.remotion_translate import translate_project
    from .scene.schema import canonical_scene_json, save_scene, validate_scene

    props = _scene_props(args)
    report = translate_project(
        args.directory,
        args.entry,
        composition=args.composition,
        width=args.width,
        height=args.height,
        fps=args.fps,
        duration_in_frames=args.duration_in_frames,
        props=props if (args.props or args.prop) else None,
    )
    if args.scene_output is not None:
        if report.get("native_scene") is None:
            raise ValueError(
                "Translation requires the original runtime; no native scene can be written"
            )
        scene = validate_scene(report["native_scene"])
        scene_path = save_scene(scene, args.scene_output)
        report["scene_output"] = str(scene_path.resolve())
        report["scene_digest"] = __import__("hashlib").sha256(
            canonical_scene_json(scene).encode("utf8")
        ).hexdigest()
    if args.output is not None:
        output = args.output.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(
            json.dumps(report, sort_keys=True, ensure_ascii=False), encoding="utf8"
        )
        os.replace(temporary, output)
        report["report_output"] = str(output)
    return report


def _remotion_frozen(args) -> dict:
    from .scene import remotion as remote
    from .scene import remotion_translate as translate

    action = args.frozen_action
    if action == "list":
        return {"root": str(Path(args.root).resolve()), "artifacts": translate.list_frozen(args.root)}
    if action == "status":
        return translate.frozen_status(args.root, args.metadata_path)
    if action == "create":
        fingerprint = args.source_fingerprint
        if fingerprint is None:
            fingerprint = remote.project_fingerprint(args.root, args.source_entry)
        return translate.create_frozen_fallback(
            args.root,
            composition=args.composition,
            source_fingerprint=fingerprint,
            media=args.media,
            source_entry=args.source_entry,
            fps=args.fps,
            duration_in_frames=args.duration_in_frames,
            width=args.width,
            height=args.height,
            playback_only=not args.editable,
        )
    if action == "rebake":
        return translate.rebake_frozen(
            args.root,
            args.metadata_path,
            args.media,
            source_entry=args.source_entry,
        )
    if action == "playback":
        return translate.frozen_playback_plan(args.metadata_path, args.root)
    if action == "extensions":
        from .scene.remotion_translate import extension_boundary, extension_report

        if args.extension is not None:
            return extension_boundary(args.extension)
        return {"extensions": extension_report()}
    raise ValueError(f"Unknown frozen action: {action}")


def _execute_remotion(args) -> dict:
    from .scene import remotion

    action = args.remotion_action
    if action == "inventory":
        return _remotion_inventory(args)
    if action == "diagnose":
        return remotion.runtime_diagnostics(
            args.directory,
            entry=args.entry,
            runtime_dir=args.runtime_dir,
            browser=args.browser,
            node=args.node,
        )
    if action == "trust":
        return remotion.trust_project(args.directory, entry=args.entry)
    if action == "untrust":
        return remotion.revoke_trust(
            args.directory, entry=args.entry, fingerprint=args.fingerprint
        )
    if action == "use-runtime":
        return remotion.use_runtime(
            args.directory,
            args.runtime_dir,
            browser=args.browser,
            node=args.node,
        )
    if action == "clear-runtime":
        return remotion.clear_runtime_config(args.directory)
    if action == "install":
        return remotion.install_runtime(
            args.directory,
            entry=args.entry,
            package_manager=args.package_manager,
            browser=args.browser,
            execute=args.execute,
            confirm=args.confirm,
            timeout=args.timeout,
        )
    if action == "translate":
        return _remotion_translate(args)
    if action == "frozen":
        return _remotion_frozen(args)
    if action == "discover":
        return remotion.discover_compositions(
            args.directory,
            entry=args.entry,
            runtime_dir=args.runtime_dir,
            node=args.node,
            browser=args.browser,
            worker_script=args.worker_script,
            trusted_fingerprint=args.trusted_fingerprint,
            trust_store=not args.no_trust_store,
            timeout=args.timeout,
        )
    if action == "render":
        props = _scene_props(args)
        return remotion.render_composition(
            args.directory,
            args.composition,
            args.output,
            entry=args.entry,
            props=props,
            runtime_dir=args.runtime_dir,
            node=args.node,
            browser=args.browser,
            worker_script=args.worker_script,
            trusted_fingerprint=args.trusted_fingerprint,
            trust_store=not args.no_trust_store,
            timeout=args.timeout,
            codec=args.codec,
            pixel_format=args.pixel_format,
            transparent=not args.opaque,
            muted=args.muted,
            frame_range=tuple(args.frame_range) if args.frame_range else None,
            overwrite=args.overwrite,
        )
    raise ValueError(f"Unknown remotion action: {action}")


def _add_scene_commands(sub):
    scene = sub.add_parser(
        "scene", help="Validate, patch, preview, compile and render native scenes"
    )
    scene_sub = scene.add_subparsers(dest="scene_action", required=True)

    listing = scene_sub.add_parser("list", help="Scan scene JSON documents under roots")
    listing.add_argument("roots", nargs="*", type=Path)

    show = scene_sub.add_parser("show", help="Print a validated scene record")
    show.add_argument("scene", type=Path)

    controls = scene_sub.add_parser(
        "controls", help="Print the native editable control inventory for a scene"
    )
    controls.add_argument("scene", type=Path)

    validate = scene_sub.add_parser("validate", help="Validate a scene JSON document")
    validate.add_argument("scene", type=Path)

    migrate = scene_sub.add_parser("migrate", help="Migrate a legacy scene document")
    migrate.add_argument("scene", type=Path)
    migrate.add_argument("--output", type=Path)

    patch = scene_sub.add_parser("patch", help="Apply validated scene path patches")
    patch.add_argument("scene", type=Path)
    patch.add_argument(
        "--set",
        action="append",
        required=True,
        metavar="PATH=JSON",
        help="Patch assignment such as layers[0].box.width=0.5",
    )
    patch.add_argument("--output", type=Path)

    def common_props(cmd):
        cmd.add_argument("--props", type=Path, help="JSON props object file")
        cmd.add_argument(
            "--prop",
            action="append",
            default=[],
            metavar="KEY=JSON",
            help="Prop override merged after --props",
        )

    def common_render(cmd):
        common_props(cmd)
        cmd.add_argument("--root", type=Path, help="Project root (defaults to scene directory)")
        cmd.add_argument("--width", type=int)
        cmd.add_argument("--height", type=int)
        cmd.add_argument("--transparent", action="store_true")
        cmd.add_argument("--overwrite", action="store_true")

    preview = scene_sub.add_parser("preview", help="Render one cached preview frame to PNG")
    preview.add_argument("scene", type=Path)
    preview.add_argument("output", type=Path)
    preview.add_argument("--frame", type=int, default=0)
    preview.add_argument("--loop", action="store_true")
    common_render(preview)

    still = scene_sub.add_parser("still", help="Render one still PNG through the evaluator")
    still.add_argument("scene", type=Path)
    still.add_argument("output", type=Path)
    still.add_argument("--frame", type=int, default=0)
    common_render(still)

    frames = scene_sub.add_parser("frames", help="Render a PNG frame sequence")
    frames.add_argument("scene", type=Path)
    frames.add_argument("output", type=Path)
    frames.add_argument("--start", type=int, default=0)
    frames.add_argument("--end", type=int)
    frames.add_argument("--pattern")
    common_render(frames)

    overlay = scene_sub.add_parser("overlay", help="Render transparent RGBA video")
    overlay.add_argument("scene", type=Path)
    overlay.add_argument("output", type=Path)
    overlay.add_argument("--start", type=int, default=0)
    overlay.add_argument("--end", type=int)
    overlay.add_argument("--codec", default="prores4444")
    overlay.add_argument("--with-audio", action="store_true")
    overlay.add_argument("--opaque", action="store_true")
    common_render(overlay)

    audio = scene_sub.add_parser("audio", help="Render the compiled audio bus")
    audio.add_argument("scene", type=Path)
    audio.add_argument("output", type=Path)
    audio.add_argument("--codec", default="pcm_s16le")
    common_render(audio)

    video = scene_sub.add_parser("video", help="Compile and render a video via the project pipeline")
    video.add_argument("scene", type=Path)
    video.add_argument("output", type=Path)
    video.add_argument("--preview", action="store_true")
    video.add_argument("--no-mux-audio", dest="mux_audio", action="store_false")
    video.set_defaults(mux_audio=True)
    common_render(video)

    compile_cmd = scene_sub.add_parser("compile", help="Compile scene records and baked media")
    compile_cmd.add_argument("scene", type=Path)
    compile_cmd.add_argument("--root", type=Path)
    compile_cmd.add_argument("--media-dir", default="motion-media")
    compile_cmd.add_argument("--output", type=Path)
    compile_cmd.add_argument("--overwrite", action="store_true")
    compile_cmd.add_argument("--no-audio", action="store_true")
    common_props(compile_cmd)

    chunked = scene_sub.add_parser("chunked", help="Render lossless chunks and join them")
    chunked.add_argument("scene", type=Path)
    chunked.add_argument("output", type=Path)
    chunked.add_argument("--start", type=int, default=0)
    chunked.add_argument("--end", type=int)
    chunked.add_argument("--chunk-size", type=int, default=8)
    chunked.add_argument("--workers", type=int, default=1)
    chunked.add_argument("--retries", type=int, default=0)
    chunked.add_argument("--mux-audio", action="store_true")
    chunked.add_argument("--poll-interval", type=float, default=0.01)
    common_render(chunked)

    bundle = scene_sub.add_parser("bundle", help="Bundle scene JSON, assets and fonts")
    bundle.add_argument("scene", type=Path)
    bundle.add_argument("output", type=Path)
    bundle.add_argument("--root", type=Path)
    bundle.add_argument("--overwrite", action="store_true")
    common_props(bundle)


def _add_remotion_commands(sub):
    remotion = sub.add_parser(
        "remotion", help="Inspect Remotion compatibility, trust, runtime and workers"
    )
    rem_sub = remotion.add_subparsers(dest="remotion_action", required=True)

    inventory = rem_sub.add_parser("inventory", help="Query the pinned 4.0.549 inventory")
    inventory.add_argument("--query")
    inventory.add_argument("--family")
    inventory.add_argument("--surface")
    inventory.add_argument("--mode", choices=["native", "managed", "frozen", "missing"])
    inventory.add_argument("--status")
    inventory.add_argument("--search")
    inventory.add_argument("--claimed", action="store_true", default=None)
    inventory.add_argument("--counts", action="store_true")
    inventory.add_argument("--refresh", action="store_true")

    diagnose = rem_sub.add_parser("diagnose", help="Inspect pinned runtime without executing code")
    diagnose.add_argument("directory", type=Path)
    diagnose.add_argument("--entry", default="index.tsx")
    diagnose.add_argument("--runtime-dir", type=Path)
    diagnose.add_argument("--browser", type=Path)
    diagnose.add_argument("--node", type=Path)

    trust = rem_sub.add_parser("trust", help="Explicitly trust the current project fingerprint")
    trust.add_argument("directory", type=Path)
    trust.add_argument("--entry", default="index.tsx")

    untrust = rem_sub.add_parser("untrust", help="Revoke project trust")
    untrust.add_argument("directory", type=Path)
    untrust.add_argument("--entry", default="index.tsx")
    untrust.add_argument("--fingerprint")

    use_runtime = rem_sub.add_parser("use-runtime", help="Record an explicit pinned runtime")
    use_runtime.add_argument("directory", type=Path)
    use_runtime.add_argument("runtime_dir", type=Path)
    use_runtime.add_argument("--browser", type=Path)
    use_runtime.add_argument("--node", type=Path)

    clear_runtime = rem_sub.add_parser("clear-runtime", help="Forget the configured runtime")
    clear_runtime.add_argument("directory", type=Path)

    install = rem_sub.add_parser("install", help="Plan or explicitly run a pinned install")
    install.add_argument("directory", type=Path)
    install.add_argument("--entry", default="index.tsx")
    install.add_argument("--package-manager")
    install.add_argument("--browser", type=Path)
    install.add_argument("--execute", action="store_true")
    install.add_argument("--confirm", action="store_true")
    install.add_argument("--timeout", type=float, default=600.0)

    translate = rem_sub.add_parser("translate", help="Translate static TSX subset into a scene report")
    translate.add_argument("directory", type=Path)
    translate.add_argument("--entry", default="index.tsx")
    translate.add_argument("--composition")
    translate.add_argument("--width", type=int, default=1280)
    translate.add_argument("--height", type=int, default=720)
    translate.add_argument("--fps", default="30")
    translate.add_argument("--duration-in-frames", type=int, default=90)
    translate.add_argument("--props", type=Path)
    translate.add_argument("--prop", action="append", default=[], metavar="KEY=JSON")
    translate.add_argument("--output", type=Path, help="Write the conversion report JSON")
    translate.add_argument("--scene-output", type=Path, help="Write the native scene JSON")

    def trust_options(cmd):
        cmd.add_argument("--trusted-fingerprint")
        cmd.add_argument("--no-trust-store", action="store_true")

    discover = rem_sub.add_parser("discover", help="Discover compositions in the sandboxed worker")
    discover.add_argument("directory", type=Path)
    discover.add_argument("--entry", default="index.tsx")
    discover.add_argument("--runtime-dir", type=Path)
    discover.add_argument("--node", type=Path)
    discover.add_argument("--browser", type=Path)
    discover.add_argument("--worker-script", type=Path)
    discover.add_argument("--timeout", type=float, default=120.0)
    trust_options(discover)

    render = rem_sub.add_parser("render", help="Render a composition through the sandboxed worker")
    render.add_argument("directory", type=Path)
    render.add_argument("composition")
    render.add_argument("output", type=Path)
    render.add_argument("--entry", default="index.tsx")
    render.add_argument("--props", type=Path)
    render.add_argument("--prop", action="append", default=[], metavar="KEY=JSON")
    render.add_argument("--runtime-dir", type=Path)
    render.add_argument("--node", type=Path)
    render.add_argument("--browser", type=Path)
    render.add_argument("--worker-script", type=Path)
    render.add_argument("--timeout", type=float, default=600.0)
    render.add_argument("--codec", default="prores4444")
    render.add_argument("--pixel-format", default="yuva444p10le")
    render.add_argument("--opaque", action="store_true")
    render.add_argument("--muted", action="store_true")
    render.add_argument("--frame-range", nargs=2, type=int, metavar=("START", "END"))
    render.add_argument("--overwrite", action="store_true")
    trust_options(render)

    frozen = rem_sub.add_parser("frozen", help="Frozen fallback artifacts and stale detection")
    frozen_sub = frozen.add_subparsers(dest="frozen_action", required=True)
    frozen_list = frozen_sub.add_parser("list")
    frozen_list.add_argument("root", type=Path)
    frozen_status = frozen_sub.add_parser("status")
    frozen_status.add_argument("root", type=Path)
    frozen_status.add_argument("metadata_path", type=Path)
    frozen_create = frozen_sub.add_parser("create")
    frozen_create.add_argument("root", type=Path)
    frozen_create.add_argument("--composition", required=True)
    frozen_create.add_argument("--media", type=Path, required=True)
    frozen_create.add_argument("--source-entry", default="index.tsx")
    frozen_create.add_argument("--source-fingerprint")
    frozen_create.add_argument("--fps", default="30")
    frozen_create.add_argument("--duration-in-frames", type=int, default=1)
    frozen_create.add_argument("--width", type=int)
    frozen_create.add_argument("--height", type=int)
    frozen_create.add_argument("--editable", action="store_true")
    frozen_rebake = frozen_sub.add_parser("rebake")
    frozen_rebake.add_argument("root", type=Path)
    frozen_rebake.add_argument("metadata_path", type=Path)
    frozen_rebake.add_argument("media", type=Path)
    frozen_rebake.add_argument("--source-entry")
    frozen_playback = frozen_sub.add_parser("playback")
    frozen_playback.add_argument("root", type=Path)
    frozen_playback.add_argument("metadata_path", type=Path)
    frozen_extensions = frozen_sub.add_parser("extensions")
    frozen_extensions.add_argument("--extension")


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
    _add_scene_commands(sub)
    _add_remotion_commands(sub)


def execute(store, args):
    if args.action == "init":
        return initialize(args.directory)
    if args.action == "list":
        return {
            "compositions": _run(
                args.directory, args.entry, "compositions", ["--quiet"], args.browser
            ).split()
        }
    if args.action == "scene":
        return _execute_scene(args)
    if args.action == "remotion":
        return _execute_remotion(args)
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
