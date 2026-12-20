"""Handler for the MCP `query` tool."""

from __future__ import annotations

import hashlib
from typing import Any, Literal

from ..timing import FrameRange
from ._context import (
    analysis,
    components,
    edit_ops,
    handoff,
    library,
    media,
    multicam,
    observations,
    scene_patch,
    scene_remotion,
    scene_schema,
    tracking,
)
from ._query_scoring import query_instruments, query_score


def handle_query(
    ctx,
    kind: Literal[
        "project",
        "catalog",
        "sequence",
        "probe",
        "sync",
        "track",
        "multicam",
        "branches",
        "observations",
        "analysis",
        "components",
        "instances",
        "handles",
        "scenes",
        "remotion",
        "score",
        "instruments",
        "search",
        "cost",
        "handoff",
        "moments",
        "typography",
    ] = "project",
    sequence: str = "main",
    search: str = "",
    options: dict | None = None,
) -> dict[str, Any]:
    """Read a snapshot or propose edits. Probe accepts asset_id/path. Track accepts track/clip_id/box with optional start/end/step/weighting/scale/resume_at anchors. Sync accepts master/angles/by. Multicam accepts a switch list. Observations filter or map source times; analysis detects local speech, beats, onsets or shots and returns operations. Components lists packages by search/intent; instances lists generated instances with manual overrides; handles reports source handle availability per clip. Scenes lists, shows, inspects, reports metadata or returns native editable controls (action='controls') for project-local scene JSON via options action/scene/path/props/directory. Remotion queries the pinned inventory (options action='inventory' or 'report') or statically inspects a project without running code (action='inspect', directory, entry, props). Score selects built-in exercises (options.exercise) or project-local score/performance files and returns summaries, notes, chords, voices, clock points, performance or render plans via options.action. Instruments lists the instrument index, inspects one entry/coverage, or classifies audition candidates via options.action='auditions' and options.requested. Score action='edit_view' returns synchronized piano-roll/meter/tempo/notation/control lanes. Cost compares two revisions/branches and explains preview/delivery reuse via options before/after/window/sequence. Handoff verifies or runs an offline preflight on a project-relative package via options action/target. Moments runs read-only source/timeline mapping, cut neighborhoods, region classification, selection and repair inspection via options.action. Typography lists editable objects, glyph coverage, SVG requirements, rasterizer status and saved styles via options.action."""
    project = ctx.store.load()
    opts = options or {}
    if kind == "moments":
        from .. import moments as editorial_moments
        from ..repair import inspect_repair

        action = opts.get("action", "select")
        seq_name = opts.get("sequence", sequence)
        if not isinstance(seq_name, str) or not seq_name:
            raise ValueError("Moments sequence must be a non-empty string")
        clip_key = opts.get("clip_id", opts.get("clip"))
        if action in ("map", "map_source_range"):
            start = opts.get("start")
            end = opts.get("end")
            if start is None or end is None:
                raise ValueError("Moments map requires options.start and options.end")
            data = editorial_moments.map_source_range(
                project,
                seq_name,
                start=start,
                end=end,
                asset=opts.get("asset"),
                clip_id=clip_key,
                track=opts.get("track"),
                include_disabled=bool(opts.get("include_disabled", False)),
            )
        elif action in ("at", "timeline_to_source"):
            frame = opts.get("frame")
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise ValueError("Moments at requires an integer options.frame")
            data = editorial_moments.timeline_to_source(
                project, seq_name, frame, track=opts.get("track")
            )
        elif action in ("cut", "cut_neighborhood"):
            frame = opts.get("frame")
            if frame is not None and (
                isinstance(frame, bool) or not isinstance(frame, int)
            ):
                raise ValueError("Moments cut frame must be an integer")
            before = opts.get("before", 1)
            after = opts.get("after", 1)
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in (before, after)
            ):
                raise ValueError("Moments cut before/after must be non-negative integers")
            data = editorial_moments.cut_neighborhood(
                project,
                seq_name,
                frame=frame,
                clip_id=clip_key,
                before=before,
                after=after,
            )
        elif action in ("classify", "classify_region"):
            frame = opts.get("frame")
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise ValueError("Moments classify requires an integer options.frame")
            if "region" not in opts:
                raise ValueError("Moments classify requires options.region")
            data = editorial_moments.classify_region(
                project, ctx.root, frame, opts["region"], sequence=seq_name
            )
        elif action == "select":
            source = opts.get("source")
            if source is not None and (
                not isinstance(source, (list, tuple)) or len(source) != 2
            ):
                raise ValueError("Moments select source must be a two-item list")
            data = editorial_moments.select(
                project,
                ctx.root,
                sequence=seq_name,
                frame=opts.get("frame"),
                region=opts.get("region"),
                source=source,
                transcript=opts.get("transcript"),
                asset=opts.get("asset"),
                clip_id=clip_key,
                kind=opts.get("kind"),
                require_unique=bool(opts.get("require_unique", False)),
            )
        elif action in ("repair_inspect", "repair"):
            data = inspect_repair(
                project,
                ctx.root,
                instance=opts.get("instance"),
                search=opts.get("search", ""),
            )
        else:
            raise ValueError(
                "Moments query action must be map_source_range, timeline_to_source, "
                "cut_neighborhood, classify_region, select or repair_inspect"
            )
        data = {"revision": project.revision, **data}
    elif kind == "typography":
        from .. import typography as editorial_typography

        action = opts.get("action", "find")
        seq_name = opts.get("sequence", sequence)
        if not isinstance(seq_name, str) or not seq_name:
            raise ValueError("Typography sequence must be a non-empty string")
        if action == "find":
            data = editorial_typography.find_typography(
                project,
                ctx.root,
                sequence=seq_name,
                kind=opts.get("object_kind", opts.get("type")),
                search=opts.get("search", ""),
                clip=opts.get("clip"),
                frame=opts.get("frame"),
                region=opts.get("region"),
            )
        elif action == "coverage":
            text = opts.get("text")
            if not isinstance(text, str) or not text:
                raise ValueError("Typography coverage requires non-empty options.text")
            fallbacks = opts.get("fallbacks", [])
            if not isinstance(fallbacks, list) or any(
                not isinstance(item, str) or not item for item in fallbacks
            ):
                raise ValueError("Typography fallbacks must be a list of paths")
            font_index = opts.get("font_index", 0)
            if isinstance(font_index, bool) or not isinstance(font_index, int):
                raise ValueError("Typography font_index must be an integer")
            data = editorial_typography.glyph_coverage(
                text,
                opts.get("font_file"),
                root=ctx.root,
                font_index=font_index,
                fallbacks=fallbacks,
            )
        elif action in ("rasterizer_status", "rasterizer-status"):
            data = editorial_typography.rasterizer_status()
        elif action in ("svg_requirements", "svg-requirements"):
            svg = opts.get("svg")
            if not isinstance(svg, str) or not svg:
                raise ValueError("Typography svg_requirements requires options.svg")
            target = svg if svg.lstrip().startswith("<") else str(ctx.local(svg))
            data = editorial_typography.svg_requirements(target, ctx.root)
        elif action == "styles":
            data = editorial_typography.load_title_styles(ctx.root)
        elif action in ("get_style", "style"):
            name = opts.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("Typography get_style requires options.name")
            data = editorial_typography.get_title_style(ctx.root, name).model_dump(
                mode="json"
            )
        else:
            raise ValueError(
                "Typography query action must be find, coverage, rasterizer_status, "
                "svg_requirements, styles or get_style"
            )
    elif kind == "handoff":
        action = opts.get("action", "preflight")
        raw_target = opts.get("target")
        if not isinstance(raw_target, str) or not raw_target:
            raise ValueError("Handoff query requires options.target")
        target = ctx.local(raw_target)
        check_unlisted = opts.get("check_unlisted", True)
        if not isinstance(check_unlisted, bool):
            raise ValueError("Handoff check_unlisted must be a boolean")
        if action == "verify":
            data = handoff.verify_handoff(
                target, check_unlisted=check_unlisted
            )
        elif action == "preflight":
            raw_root = opts.get("root")
            if raw_root is not None and (
                not isinstance(raw_root, str) or not raw_root
            ):
                raise ValueError("Handoff root must be a project-relative path")
            bundle_root = ctx.local(raw_root) if raw_root is not None else None
            raw_search = opts.get("search_roots", [])
            if not isinstance(raw_search, list) or any(
                not isinstance(item, str) or not item for item in raw_search
            ):
                raise ValueError(
                    "Handoff search_roots must be a list of project-relative paths"
                )
            raw_resolve = opts.get("resolve", {})
            if not isinstance(raw_resolve, dict) or any(
                not isinstance(key, str)
                or not isinstance(value, str)
                or not value
                for key, value in raw_resolve.items()
            ):
                raise ValueError(
                    "Handoff resolve must map dependency IDs to project-relative paths"
                )
            check_tools = opts.get("check_tools", True)
            strict_engine = opts.get("strict_engine", False)
            if not isinstance(check_tools, bool) or not isinstance(
                strict_engine, bool
            ):
                raise ValueError(
                    "Handoff check_tools and strict_engine must be booleans"
                )
            data = handoff.preflight_handoff(
                target,
                root=bundle_root,
                search_roots=[ctx.local(item) for item in raw_search],
                resolve={
                    key: ctx.local(value) for key, value in raw_resolve.items()
                },
                check_tools=check_tools,
                strict_engine=strict_engine,
                check_unlisted=check_unlisted,
            )
        else:
            raise ValueError(
                "Handoff query action must be verify or preflight; use the "
                "handoff CLI for relink, reseal, package creation and edits"
            )
    elif kind == "cost":
        from ..compare import resolve_variant
        from ..cost import change_report

        before_spec = opts.get("before", "current")
        after_spec = opts.get("after", "current")
        if not isinstance(before_spec, str) or not isinstance(after_spec, str):
            raise ValueError("Cost before/after must be variant strings")
        before_project, _ = resolve_variant(ctx.store, before_spec)
        after_project, _ = resolve_variant(ctx.store, after_spec)
        seq_name = opts.get("sequence", sequence)
        if not isinstance(seq_name, str):
            raise ValueError("Cost sequence must be a string")
        win = None
        raw_window = opts.get("window")
        if raw_window is not None:
            if (
                not isinstance(raw_window, (list, tuple))
                or len(raw_window) != 2
            ):
                raise ValueError("Cost window must be a two-item list")
            seq_obj = after_project.sequence(seq_name)
            win = FrameRange(
                start=seq_obj.resolve_time(raw_window[0]),
                end=seq_obj.resolve_time(raw_window[1]),
            )
        data = {
            "before": before_spec,
            "after": after_spec,
            **change_report(
                before_project,
                after_project,
                ctx.root,
                sequence=seq_name,
                window=win,
            ),
        }
    elif kind == "branches":
        name = opts.get("name")
        if name:
            data = {"branch": ctx.store.branch(name).model_dump(mode="json")}
        else:
            data = {
                "branches": [
                    {"name": key, "revision": value.revision}
                    for key, value in sorted(ctx.store.branches().items())
                ]
            }
    elif kind == "catalog":
        data = library.catalog(project, ctx.root, search)
    elif kind == "sequence":
        seq = project.sequence(sequence)
        data = {"sequence": seq.model_dump(mode="json"), "orphans": seq.orphans}
    elif kind == "probe":
        op = edit_ops.Register(asset=media.probe(opts["asset_id"], ctx.local(opts["path"])))
        data = {"operations": [op.model_dump(mode="json")]}
    elif kind == "sync":
        data = multicam.sync(project, ctx.root, **opts)
    elif kind == "track":
        data = tracking.track_region(project, ctx.root, sequence, **opts)
    elif kind == "multicam":
        ops = multicam.Multicam(sequence=sequence, **opts).edits(project)
        data = {"operations": [op.model_dump(mode="json") for op in ops]}
    elif kind == "observations":
        if opts.get("timeline"):
            window = (
                FrameRange.model_validate(opts["window"]) if opts.get("window") else None
            )
            data = observations.timeline_observations(
                project,
                sequence=sequence,
                window=window,
                asset=opts.get("asset"),
                kind=opts.get("kind"),
                clip_id=opts.get("clip_id"),
                include_stale=opts.get("include_stale", False),
            )
        else:
            data = observations.query_observations(
                project,
                asset=opts.get("asset"),
                kind=opts.get("kind"),
                include_stale=opts.get("include_stale", False),
            )
    elif kind == "analysis":
        options = dict(opts)
        asset = options.pop("asset")
        analysis_kind = options.pop("kind")
        cache = options.pop("cache", True)
        data = analysis.analyze_asset(
            project, ctx.root, asset, analysis_kind, cache=cache, **options
        )
    elif kind == "components":
        data = {
            "components": components.list_components(
                ctx.root,
                search=opts.get("search", search),
                intent=opts.get("intent"),
            )
        }
    elif kind == "instances":
        data = components.inspect_instances(
            project,
            search=opts.get("search", search),
            instance=opts.get("instance"),
            component=opts.get("component"),
        )
    elif kind == "handles":
        data = components.source_handles(
            project,
            sequence=sequence,
            search=opts.get("search", search),
            clip_id=opts.get("clip_id"),
            asset_id=opts.get("asset_id"),
        )
    elif kind == "scenes":
        action = opts.get("action", "list")
        directory = opts.get("directory", ".")
        if not isinstance(directory, str):
            raise ValueError("Scene directory must be a project-relative path")
        base = ctx.local(directory)
        if not base.is_dir():
            raise NotADirectoryError(f"Scene directory does not exist: {directory}")
        registry = scene_schema.SceneRegistry([base])
        if action == "folders":
            data = {"folders": registry.folders()}
        elif action == "list":
            data = {
                "directory": base.relative_to(ctx.root).as_posix(),
                "scenes": [item.model_dump(mode="json") for item in registry.scan()],
                "folders": registry.folders(),
            }
        elif action in ("show", "inspect", "metadata", "controls"):
            spec = opts.get("scene")
            if not isinstance(spec, str) or not spec:
                raise ValueError("Scene selection requires a scene path or id")
            scene_obj, scene_file = ctx.scene_target(spec, base)
            props = opts.get("props")
            if props is not None and not isinstance(props, dict):
                raise ValueError("Scene props must be a JSON object")
            resolved = scene_schema.resolve_props(scene_obj, props)
            effective = scene_schema.effective_metadata(scene_obj, resolved).model_dump(
                mode="json"
            )
            relative = scene_file.relative_to(ctx.root).as_posix()
            if action == "metadata":
                data = {
                    "scene": relative,
                    "metadata": scene_patch.scene_metadata_report(scene_obj),
                    "effective_metadata": effective,
                    "resolved_props": resolved,
                }
            elif action == "inspect":
                path_spec = opts.get("path")
                if not isinstance(path_spec, str) or not path_spec:
                    raise ValueError("Scene inspection requires a property path")
                data = {
                    "scene": relative,
                    "path": path_spec,
                    "value": scene_patch.inspect_scene(scene_obj, path_spec),
                    "effective_metadata": effective,
                }
            elif action == "controls":
                canonical = scene_schema.canonical_scene_json(scene_obj)
                data = {
                    "scene": relative,
                    "scene_path": relative,
                    "scene_digest": hashlib.sha256(
                        canonical.encode("utf8")
                    ).hexdigest(),
                    "controls": scene_patch.native_controls(scene_obj),
                    "effective_metadata": effective,
                    "resolved_props": resolved,
                }
            else:
                data = {
                    "scene": scene_patch.inspect_scene(scene_obj),
                    "scene_path": relative,
                    "effective_metadata": effective,
                    "resolved_props": resolved,
                }
        else:
            raise ValueError(
                "Scene query action must be list, folders, show, inspect, metadata or controls"
            )
    elif kind == "remotion":
        action = opts.get("action", "inventory")
        if action == "inventory":
            mode = opts.get("mode")
            if mode is not None and mode not in ("native", "managed", "frozen", "missing"):
                raise ValueError("Remotion mode must be native, managed, frozen or missing")
            claimed = opts.get("claimed")
            if claimed is not None and not isinstance(claimed, bool):
                raise ValueError("Remotion claimed filter must be a boolean")
            for key in ("family", "surface", "status", "search"):
                if opts.get(key) is not None and not isinstance(opts.get(key), str):
                    raise ValueError(f"Remotion {key} filter must be a string")
            needle = opts.get("search", search)
            rows = scene_remotion.inventory_query(
                family=opts.get("family"),
                surface=opts.get("surface"),
                execution_mode=mode,
                evidence_status=opts.get("status"),
                coverage_claimed=claimed,
                search=needle or None,
            )
            inventory = scene_remotion.load_inventory()
            data = {
                "inventory_id": inventory.get("inventory_id"),
                "pinned_version": scene_remotion.REMOTION_VERSION,
                "counts": scene_remotion.inventory_counts(inventory),
                "count": len(rows),
                "items": rows,
            }
        elif action == "report":
            data = scene_remotion.inventory_report()
        elif action == "inspect":
            directory = opts.get("directory", ".")
            entry = opts.get("entry", "index.tsx")
            if not isinstance(directory, str) or not isinstance(entry, str):
                raise ValueError("Remotion directory and entry must be strings")
            project_dir = ctx.local(directory)
            if not project_dir.is_dir():
                raise NotADirectoryError(
                    f"Remotion project directory does not exist: {directory}"
                )
            props = opts.get("props")
            if props is not None and not isinstance(props, dict):
                raise ValueError("Remotion props must be a JSON object")
            info = scene_remotion.inspect_project(project_dir, entry=entry, props=props)
            data = {
                **info,
                "project": project_dir.relative_to(ctx.root).as_posix(),
                "trusted": scene_remotion.is_trusted(project_dir, entry=entry),
            }
        else:
            raise ValueError("Remotion query action must be inventory, report or inspect")
    elif kind == "score":
        data = query_score(ctx, opts)
    elif kind == "instruments":
        return query_instruments(ctx, search, opts, revision=project.revision)
    elif kind == "search":
        from ..search import build_index, query_search

        action = opts.get("action", "query")
        if action == "index":
            data = build_index(
                project,
                ctx.root,
                opts["asset_id"],
                interval=opts.get("interval", "1/2"),
                start=opts.get("start", 0),
                end=opts.get("end"),
                cache=opts.get("cache", True),
                refresh=opts.get("refresh", False),
            )
        elif action == "query":
            image = opts.get("image")
            if image is not None:
                if not isinstance(image, str):
                    raise ValueError("image must be a project-relative path string")
                image = ctx.local(image).relative_to(ctx.root).as_posix()
            data = query_search(
                project,
                ctx.root,
                sequence=opts.get("sequence", sequence),
                image=image,
                text=opts.get("text"),
                asset_id=opts.get("asset_id"),
                interval=opts.get("interval", "1/2"),
                threshold=opts.get("threshold", 0.6),
                limit=opts.get("limit", 10),
                context=opts.get("context", 1),
                cache=opts.get("cache", True),
            )
        else:
            raise ValueError("Search action must be index or query")
    else:
        data = project.model_dump(mode="json")
    return {"revision": project.revision, **data}
