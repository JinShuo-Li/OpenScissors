"""JSON CLI wrappers for the editorial moment, repair and typography tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import moments, repair, typography
from .compare import resolve_variant
from .store import Store
from .timing import FrameRange


def _reject_constant(value: str):
    raise ValueError(f"Non-finite JSON value is not allowed: {value}")


def _load_json_argument(value: str, label: str):
    if value == "-":
        text = sys.stdin.read()
    else:
        path = Path(value)
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {value}")
        text = path.read_text(encoding="utf8")
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid {label} JSON: {exc}") from exc


def _load_request(args, label: str) -> dict:
    data = _load_json_argument(args.request, label)
    if not isinstance(data, dict):
        raise ValueError(f"{label} request must be a JSON object")
    return data


def _window(sequence, values):
    if values is None:
        return None
    return FrameRange(
        start=sequence.resolve_time(values[0]),
        end=sequence.resolve_time(values[1]),
    )


def _loop_project(store: Store, spec: str):
    candidate = Path(spec)
    if candidate.is_file():
        return Store(candidate).load()
    project, _ = resolve_variant(store, spec)
    return project


def _parse_aspects(values):
    if not values:
        return None
    aspects = []
    for value in values:
        if ":" not in value:
            raise ValueError(f"Aspect must be NAME:WxH, got {value!r}")
        # Split on the last colon so ratio-style names like 16:9:640x360 work.
        name, size = value.rsplit(":", 1)
        if not name or "x" not in size.lower():
            raise ValueError(f"Aspect must be NAME:WxH, got {value!r}")
        width, height = size.lower().split("x", 1)
        try:
            parsed_width, parsed_height = int(width), int(height)
        except ValueError:
            raise ValueError(f"Aspect must be NAME:WxH, got {value!r}") from None
        if parsed_width < 1 or parsed_height < 1:
            raise ValueError(f"Aspect must be NAME:WxH, got {value!r}")
        aspects.append({"name": name, "width": parsed_width, "height": parsed_height})
    return aspects


def _parse_target(value: str):
    stripped = value.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid typography target JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Typography target JSON must be an object")
        return parsed
    if ":" in stripped:
        prefix, rest = stripped.split(":", 1)
        if prefix in ("clip", "cue", "id", "caption", "card", "art"):
            key = "id" if prefix == "id" else prefix
            return {key: rest}
    path = Path(stripped)
    if path.is_file():
        data = _load_json_argument(stripped, "typography target")
        if not isinstance(data, dict):
            raise ValueError("Typography target JSON must be an object")
        return data
    return {"id": stripped}


def add_commands(commands) -> None:
    moment = commands.add_parser(
        "moments", help="Find moments: contact sheets, audio excerpts, maps, cuts, selection"
    )
    msub = moment.add_subparsers(dest="moments_action", required=True)

    sheet = msub.add_parser("sheet", help="Render a timestamped contact sheet PNG")
    sheet.add_argument("output", type=Path)
    sheet.add_argument("--sequence", default="main")
    sheet.add_argument("--window", nargs=2, metavar=("START", "END"))
    sheet.add_argument("--frames", nargs="+", type=int)
    sheet.add_argument("--columns", type=int, default=4)
    sheet.add_argument("--tile-width", type=int, default=320)
    sheet.add_argument("--no-labels", action="store_true")
    sheet.add_argument("--overwrite", action="store_true")

    audio = msub.add_parser("audio", help="Write a synchronized WAV excerpt")
    audio.add_argument("output", type=Path)
    audio.add_argument("--sequence", default="main")
    audio.add_argument("--window", nargs=2, metavar=("START", "END"))
    audio.add_argument("--solo")
    audio.add_argument("--overwrite", action="store_true")

    mapping = msub.add_parser("map", help="Map a source range to timeline occurrences")
    mapping.add_argument("--start", required=True)
    mapping.add_argument("--end", required=True)
    mapping.add_argument("--asset")
    mapping.add_argument("--clip")
    mapping.add_argument("--track")
    mapping.add_argument("--sequence", default="main")
    mapping.add_argument("--include-disabled", action="store_true")

    at = msub.add_parser("at", help="Map a timeline frame to source time")
    at.add_argument("frame", type=int)
    at.add_argument("--sequence", default="main")
    at.add_argument("--track")

    cut = msub.add_parser("cut", help="Describe cut neighborhoods around a frame or clip")
    cut.add_argument("--sequence", default="main")
    cut.add_argument("--frame", type=int)
    cut.add_argument("--clip")
    cut.add_argument("--before", type=int, default=1)
    cut.add_argument("--after", type=int, default=1)

    classify = msub.add_parser(
        "classify", help="Classify editable layers and baked content in a region"
    )
    classify.add_argument("frame", type=int)
    classify.add_argument("region", nargs=4, type=float, metavar="X Y W H")
    classify.add_argument("--sequence", default="main")

    select = msub.add_parser(
        "select", help="Select objects by frame, region, source range or transcript"
    )
    select.add_argument("--sequence", default="main")
    select.add_argument("--frame", type=int)
    select.add_argument("--region", nargs=4, type=float, metavar=("X", "Y", "W", "H"))
    select.add_argument("--source", nargs=2, metavar=("START", "END"))
    select.add_argument("--asset")
    select.add_argument("--clip")
    select.add_argument("--kind")
    select.add_argument("--transcript")
    select.add_argument("--require-unique", action="store_true")

    rep = commands.add_parser(
        "repair", help="Plan, apply, inspect and remove feathered picture repairs"
    )
    rsub = rep.add_subparsers(dest="repair_action", required=True)
    rplan = rsub.add_parser("plan", help="Return a read-only repair proposal")
    rplan.add_argument("--request", required=True, metavar="FILE|-")
    rapply = rsub.add_parser("apply", help="Apply a repair in one revision")
    rapply.add_argument("--request", required=True, metavar="FILE|-")
    rapply.add_argument("--expected", type=int)
    rapply.add_argument("--dry-run", action="store_true")
    rapply.add_argument("--reset", action="append", default=[])
    rremove = rsub.add_parser("remove", help="Remove a repair instance")
    rremove.add_argument("instance")
    rremove.add_argument("--expected", type=int)
    rremove.add_argument("--force", action="store_true")
    rinspect = rsub.add_parser("inspect", help="Inspect repair ownership and overrides")
    rinspect.add_argument("--instance")
    rinspect.add_argument("--search", default="")
    rloop = rsub.add_parser("loop", help="Render a before/after sheet and loop")
    rloop.add_argument("before", help="Before project path or variant spec")
    rloop.add_argument("after", help="After project path or variant spec")
    rloop.add_argument("output", type=Path)
    rloop.add_argument("--sequence", default="main")
    rloop.add_argument("--span", nargs=2, metavar=("START", "END"))
    rloop.add_argument("--instance")
    rloop.add_argument("--max-frames", type=int, default=12)
    rloop.add_argument("--tile-width", type=int, default=320)
    rloop.add_argument("--no-animation", action="store_true")
    rloop.add_argument("--overwrite", action="store_true")

    typ = commands.add_parser(
        "typography", help="Find, inspect, style, rasterize and revise titles"
    )
    tsub = typ.add_subparsers(dest="typography_action", required=True)
    tfind = tsub.add_parser("find", help="Find editable title, caption and art objects")
    tfind.add_argument("--sequence", default="main")
    tfind.add_argument("--kind")
    tfind.add_argument("--search", default="")
    tfind.add_argument("--clip")
    tfind.add_argument("--frame", type=int)
    tfind.add_argument("--region", nargs=4, type=float, metavar=("X", "Y", "W", "H"))
    tpreview = tsub.add_parser("preview", help="Preview a title at multiple aspects")
    tpreview.add_argument("target")
    tpreview.add_argument("output_dir", type=Path)
    tpreview.add_argument("--sequence", default="main")
    tpreview.add_argument("--aspect", action="append", default=[], metavar="NAME:WxH")
    tpreview.add_argument("--background", default="#101820")
    tpreview.add_argument("--overwrite", action="store_true")
    tpreview.add_argument("--scale", type=float, default=1.0)
    tpreview.add_argument("--style")
    tpreview.add_argument("--text")
    tpreview.add_argument("--fallback-font", action="append", default=[])
    tstyles = tsub.add_parser("styles", help="List, show or save reusable title styles")
    tssub = tstyles.add_subparsers(dest="styles_action", required=True)
    tssub.add_parser("list", help="List saved title styles")
    tsshow = tssub.add_parser("show", help="Show one saved title style")
    tsshow.add_argument("name")
    tssave = tssub.add_parser("save", help="Save a title style JSON file")
    tssave.add_argument("file", metavar="FILE")
    tssave.add_argument("--overwrite", action="store_true")
    tcoverage = tsub.add_parser("coverage", help="Inspect glyph coverage for text")
    tcoverage.add_argument("text")
    tcoverage.add_argument("--font")
    tcoverage.add_argument("--font-index", type=int, default=0)
    tcoverage.add_argument("--fallback", action="append", default=[])
    tsvg = tsub.add_parser("svg", help="Inspect, rasterize or materialize SVG masters")
    tsvgsub = tsvg.add_subparsers(dest="svg_action", required=True)
    tsvgreq = tsvgsub.add_parser("requirements", help="Report SVG feature support")
    tsvgreq.add_argument("file", type=Path)
    tsvgraster = tsvgsub.add_parser("raster", help="Rasterize SVG with the builtin engine")
    tsvgraster.add_argument("file", type=Path)
    tsvgraster.add_argument("--width", type=int, required=True)
    tsvgraster.add_argument("--height", type=int, required=True)
    tsvgraster.add_argument("--scale", type=float, default=1.0)
    tsvgraster.add_argument("--refresh", action="store_true")
    tsvgmat = tsvgsub.add_parser(
        "materialize", help="Preserve an SVG master and materialize its PNG asset"
    )
    tsvgmat.add_argument("asset_id")
    tsvgmat.add_argument("--svg", type=Path)
    tsvgmat.add_argument("--markup", type=Path)
    tsvgmat.add_argument("--width", type=int, required=True)
    tsvgmat.add_argument("--height", type=int, required=True)
    tsvgmat.add_argument("--scale", type=float, default=1.0)
    tsvgmat.add_argument("--label", default="")
    tsvgmat.add_argument("--source-text", default="")
    tsub.add_parser("rasterizer-status", help="Report builtin and optional external rasterizers")
    tplan = tsub.add_parser("plan", help="Return a read-only typography proposal")
    tplan.add_argument("--request", required=True, metavar="FILE|-")
    tapply = tsub.add_parser("apply", help="Apply a typography revision")
    tapply.add_argument("--request", required=True, metavar="FILE|-")
    tapply.add_argument("--expected", type=int)
    tapply.add_argument("--dry-run", action="store_true")
    tapply.add_argument("--reset", action="append", default=[])


def execute(store: Store, args) -> dict:
    project = store.load()
    root = store.path.parent
    command = args.command
    if command == "moments":
        action = args.moments_action
        if action == "sheet":
            seq = project.sequence(args.sequence)
            return moments.contact_sheet(
                project,
                root,
                args.output,
                sequence=args.sequence,
                window=_window(seq, args.window),
                frames=args.frames,
                columns=args.columns,
                tile_width=args.tile_width,
                labels=not args.no_labels,
                overwrite=args.overwrite,
            )
        if action == "audio":
            seq = project.sequence(args.sequence)
            return moments.audio_excerpt(
                project,
                root,
                args.output,
                sequence=args.sequence,
                window=_window(seq, args.window),
                solo=args.solo,
                overwrite=args.overwrite,
            )
        if action == "map":
            return moments.map_source_range(
                project,
                args.sequence,
                start=args.start,
                end=args.end,
                asset=args.asset,
                clip_id=args.clip,
                track=args.track,
                include_disabled=args.include_disabled,
            )
        if action == "at":
            return moments.timeline_to_source(
                project, args.sequence, args.frame, track=args.track
            )
        if action == "cut":
            return moments.cut_neighborhood(
                project,
                args.sequence,
                frame=args.frame,
                clip_id=args.clip,
                before=args.before,
                after=args.after,
            )
        if action == "classify":
            return moments.classify_region(
                project, root, args.frame, args.region, sequence=args.sequence
            )
        if action == "select":
            return moments.select(
                project,
                root,
                sequence=args.sequence,
                frame=args.frame,
                region=args.region,
                source=args.source,
                transcript=args.transcript,
                asset=args.asset,
                clip_id=args.clip,
                kind=args.kind,
                require_unique=args.require_unique,
            )
    if command == "repair":
        action = args.repair_action
        if action == "plan":
            return repair.plan_repair(project, root, _load_request(args, "repair"))
        if action == "apply":
            return repair.apply_repair(
                store,
                _load_request(args, "repair"),
                expected=args.expected,
                dry_run=args.dry_run,
                reset=args.reset,
            )
        if action == "remove":
            return repair.remove_repair(
                store, args.instance, expected=args.expected, force=args.force
            )
        if action == "inspect":
            return repair.inspect_repair(
                project, root, instance=args.instance, search=args.search
            )
        if action == "loop":
            before_project = _loop_project(store, args.before)
            after_project = _loop_project(store, args.after)
            seq = after_project.sequence(args.sequence)
            return repair.before_after_loop(
                before_project,
                after_project,
                root,
                args.output,
                sequence=args.sequence,
                span=_window(seq, args.span),
                instance=args.instance,
                max_frames=args.max_frames,
                tile_width=args.tile_width,
                animation=not args.no_animation,
                overwrite=args.overwrite,
            )
    if command == "typography":
        action = args.typography_action
        if action == "find":
            return typography.find_typography(
                project,
                root,
                sequence=args.sequence,
                kind=args.kind,
                search=args.search,
                clip=args.clip,
                frame=args.frame,
                region=args.region,
            )
        if action == "preview":
            style = None
            if args.style:
                style = _load_json_argument(args.style, "typography style")
                if not isinstance(style, dict):
                    raise ValueError("Typography style must be a JSON object")
            return typography.preview_typography(
                project,
                root,
                _parse_target(args.target),
                sequence=args.sequence,
                aspects=_parse_aspects(args.aspect),
                output_dir=args.output_dir,
                background=args.background,
                overwrite=args.overwrite,
                style=style,
                text=args.text,
                scale=args.scale,
                fallback_fonts=tuple(args.fallback_font),
            )
        if action == "styles":
            if args.styles_action == "list":
                return typography.load_title_styles(root)
            if args.styles_action == "show":
                return typography.get_title_style(root, args.name).model_dump(
                    mode="json"
                )
            if args.styles_action == "save":
                style = _load_json_argument(args.file, "typography style")
                return typography.save_title_style(
                    root, style, overwrite=args.overwrite
                )
        if action == "coverage":
            return typography.glyph_coverage(
                args.text,
                args.font,
                root=root,
                font_index=args.font_index,
                fallbacks=tuple(args.fallback),
            )
        if action == "svg":
            svg_action = args.svg_action
            if svg_action == "requirements":
                return typography.svg_requirements(args.file, root)
            if svg_action == "raster":
                return typography.rasterize_svg(
                    root,
                    args.file,
                    args.width,
                    args.height,
                    scale=args.scale,
                    refresh=args.refresh,
                )
            if svg_action == "materialize":
                if bool(args.svg) == bool(args.markup):
                    raise ValueError(
                        "Provide exactly one of --svg or --markup for materialize"
                    )
                markup = args.markup.read_text(encoding="utf8") if args.markup else None
                return typography.materialize_svg(
                    root,
                    args.asset_id,
                    None if args.svg is None else str(args.svg),
                    svg_markup=markup,
                    width=args.width,
                    height=args.height,
                    scale=args.scale,
                    label=args.label,
                    source_text=args.source_text,
                )
        if action == "rasterizer-status":
            return typography.rasterizer_status()
        if action == "plan":
            return typography.plan_typography(
                project, root, _load_request(args, "typography")
            )
        if action == "apply":
            return typography.apply_typography(
                store,
                _load_request(args, "typography"),
                expected=args.expected,
                dry_run=args.dry_run,
                reset=args.reset,
            )
    raise ValueError(f"Unknown editorial command: {command}")
