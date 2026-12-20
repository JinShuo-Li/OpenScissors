"""Small JSON interface to the same operations used by Python callers."""

import argparse
import json
import sys
from pathlib import Path


def _json_argument(value, label: str, expected_type=None):
    if value is None:
        return None
    text = value.strip()
    if text.startswith("@"):
        raw = Path(text[1:]).read_text(encoding="utf8")
    elif not text.startswith(("{", "[")):
        path = Path(text)
        if path.is_file():
            raw = path.read_text(encoding="utf8")
        else:
            raw = text
    else:
        raw = text
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {label}: {exc}") from exc
    if expected_type is not None and not isinstance(parsed, expected_type):
        raise ValueError(f"{label} must be a JSON {expected_type.__name__}")
    return parsed


def _add_component_options(parser: argparse.ArgumentParser, *, reset_paths=False):
    parser.add_argument("--selection", help="ComponentSelection JSON object or @file")
    parser.add_argument("--preset")
    parser.add_argument("--params", help="Parameter overrides as JSON object or @file")
    parser.add_argument("--tokens", help="Token overrides as JSON object or @file")
    parser.add_argument("--inputs", help="Component inputs as JSON object or @file")
    parser.add_argument("--speech-seconds", help="Speech regions JSON list of [start,end] pairs")
    parser.add_argument("--sequence", help="Selection sequence ID (default main)")
    parser.add_argument("--track", "--tracks", dest="tracks", action="append", default=None)
    parser.add_argument("--clip", "--clips", dest="clips", action="append", default=None)
    parser.add_argument("--asset", "--assets", dest="assets", action="append", default=None)
    parser.add_argument(
        "--role",
        "--roles",
        dest="roles",
        action="append",
        default=None,
        metavar="NAME=VALUE",
        help="Selection role mapping; repeat for multiple roles",
    )
    parser.add_argument(
        "--observation",
        "--observations",
        dest="observations",
        action="append",
        default=None,
        help="Observation ID to include; repeat for multiple",
    )
    parser.add_argument(
        "--occurrence",
        "--occurrences",
        dest="occurrences",
        action="append",
        default=None,
        metavar="OBSERVATION=INDEX",
        help="Explicit occurrence index for repeated observations",
    )
    parser.add_argument(
        "--range",
        dest="window",
        nargs=2,
        metavar=("START", "END"),
        help="Selection range in frames, seconds, timecode or @marker",
    )
    parser.add_argument("--expected", type=int, help="Reject stale revisions")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan the component edit without committing it",
    )
    if reset_paths:
        parser.add_argument(
            "--reset",
            dest="reset_paths",
            nargs="+",
            action="extend",
            default=[],
            metavar="PATH",
            help="Field path, prefix or * pattern to regenerate; repeatable",
        )


def _component_selection(args, project):
    ingredients = any(
        [
            args.selection,
            args.tracks,
            args.clips,
            args.assets,
            args.roles,
            args.observations,
            args.occurrences,
            args.window is not None,
            args.sequence is not None,
        ]
    )
    if not ingredients:
        return None
    if args.selection:
        if any(
            [
                args.tracks,
                args.clips,
                args.assets,
                args.roles,
                args.observations,
                args.occurrences,
                args.window is not None,
                args.sequence is not None,
            ]
        ):
            raise ValueError(
                "Use --selection or individual selection flags, not both"
            )
        return _json_argument(args.selection, "selection", dict)
    sequence = args.sequence or "main"
    selection = {
        "sequence": sequence,
        "tracks": list(args.tracks or []),
        "clips": list(args.clips or []),
        "assets": list(args.assets or []),
        "roles": {},
        "observations": list(args.observations or []),
        "occurrences": {},
    }
    for item in args.roles or []:
        if "=" not in item:
            raise ValueError("Role mappings must use NAME=VALUE")
        name, value = item.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name or not value:
            raise ValueError("Role mappings must use NAME=VALUE")
        selection["roles"][name] = value
    for item in args.occurrences or []:
        if "=" not in item:
            raise ValueError("Occurrence overrides must use OBSERVATION=INDEX")
        name, value = item.split("=", 1)
        try:
            index = int(value.strip())
        except ValueError:
            raise ValueError("Occurrence index must be an integer") from None
        if not name.strip():
            raise ValueError("Occurrence overrides must use OBSERVATION=INDEX")
        selection["occurrences"][name.strip()] = index
    if args.window is not None:
        seq = project.sequence(sequence)
        selection["range"] = {
            "start": seq.resolve_time(args.window[0]),
            "end": seq.resolve_time(args.window[1]),
        }
    return selection


def _component_payload(args, *, action, component=None, instance=None):
    payload = {"op": "component", "action": action}
    if component is not None:
        payload["component"] = component
    if instance is not None:
        payload["instance"] = instance
    if getattr(args, "preset", None) is not None:
        payload["preset"] = args.preset
    if getattr(args, "params", None) is not None:
        payload["params"] = _json_argument(args.params, "params", dict)
    if getattr(args, "tokens", None) is not None:
        payload["tokens"] = _json_argument(args.tokens, "tokens", dict)
    if getattr(args, "inputs", None) is not None:
        payload["inputs"] = _json_argument(args.inputs, "inputs", dict)
    if getattr(args, "speech_seconds", None) is not None:
        parsed = _json_argument(args.speech_seconds, "speech_seconds", list)
        payload["speech_seconds"] = parsed
    if getattr(args, "reset_paths", None):
        payload["reset"] = list(args.reset_paths)
    return payload


def _component_edit(args, project, *, action, component=None, instance=None):
    from .edit import ComponentEdit

    payload = _component_payload(
        args, action=action, component=component, instance=instance
    )
    selection = _component_selection(args, project)
    if selection is not None:
        payload["selection"] = selection
    return ComponentEdit.model_validate(payload)


def _parser() -> argparse.ArgumentParser:
    from . import (
        delivery,
        desk,
        editorial_cli,
        handoff,
        interchange,
        live,
        motion,
        packaging,
        player,
        tune,
        workers,
    )
    from .scoring import cli as scoring_cli

    parser = argparse.ArgumentParser(prog="openscissors")
    parser.add_argument("-p", "--project", type=Path, default=Path("project.osc.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    delivery.add_commands(commands)
    desk.add_commands(commands)
    editorial_cli.add_commands(commands)
    handoff.add_commands(commands)
    interchange.add_commands(commands)
    live.add_commands(commands)
    motion.add_commands(commands)
    packaging.add_commands(commands)
    player.add_commands(commands)
    scoring_cli.add_commands(commands)
    tune.add_commands(commands)
    workers.add_commands(commands)
    commands.add_parser("mcp", help="Serve this project over MCP stdio")
    init = commands.add_parser("init", help="Create an empty main sequence")
    init.add_argument("--fps", default="30", help="Exact rate such as 30000/1001")
    init.add_argument("--width", type=int, default=1920)
    init.add_argument("--height", type=int, default=1080)
    commands.add_parser("schema", help="Print the JSON Schema for edit batches")
    manifest = commands.add_parser(
        "manifest", help="Write a source manifest with fingerprints and selection"
    )
    manifest.add_argument("output", nargs="?", type=Path)
    manifest.add_argument("--sequence", default="main")
    manifest.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    manifest.add_argument("--name")
    manifest.add_argument("--overwrite", action="store_true")
    portable = commands.add_parser(
        "portable", help="Write a relocatable project copy with relative media paths"
    )
    portable.add_argument("output", type=Path)
    portable.add_argument("--overwrite", action="store_true")
    compare_cmd = commands.add_parser(
        "compare", help="Write a synchronized before/after A/B viewer for two variants"
    )
    compare_cmd.add_argument("output", type=Path)
    compare_cmd.add_argument("a", help="current, branch:NAME, rev:N or a branch name")
    compare_cmd.add_argument("b", help="current, branch:NAME, rev:N or a branch name")
    compare_cmd.add_argument("--sequence", default="main")
    compare_cmd.add_argument(
        "--range",
        dest="window",
        nargs=2,
        metavar=("START", "END"),
    )
    compare_cmd.add_argument("--blind", action="store_true", help="Hide labels and randomize order")
    compare_cmd.add_argument("--seed", type=int, default=0)
    compare_cmd.add_argument(
        "--gain-match",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Match monitor loudness between variants",
    )
    compare_cmd.add_argument("--wipe", action="store_true", help="Start in wipe mode")
    compare_cmd.add_argument("--overwrite", action="store_true")
    cost_cmd = commands.add_parser(
        "cost", help="Report changed spans and preview cost between two variants"
    )
    cost_cmd.add_argument("before", help="current, branch:NAME, rev:N or a branch name")
    cost_cmd.add_argument("after", help="current, branch:NAME, rev:N or a branch name")
    cost_cmd.add_argument("--sequence", default="main")
    cost_cmd.add_argument(
        "--range",
        dest="window",
        nargs=2,
        metavar=("START", "END"),
    )
    branch = commands.add_parser(
        "branch", help="Create and manage disposable candidate branches"
    )
    bsub = branch.add_subparsers(dest="branch_action", required=True)
    bcreate = bsub.add_parser("create", help="Snapshot the active revision as a branch")
    bcreate.add_argument("name")
    bcreate.add_argument("--expected", type=int)
    bsub.add_parser("list", help="List candidate branches")
    bshow = bsub.add_parser("show", help="Print one branch project without history")
    bshow.add_argument("name")
    bdelete = bsub.add_parser("delete", help="Discard a branch")
    bdelete.add_argument("name")
    bapply = bsub.add_parser("apply", help="Commit an edit batch to a branch")
    bapply.add_argument("name")
    bapply.add_argument("file", help="Batch path or - for stdin")
    bapply.add_argument("--expected", type=int)
    bpromote = bsub.add_parser("promote", help="Publish a branch as the active revision")
    bpromote.add_argument("name")
    bpromote.add_argument("--expected", type=int)
    bpromote.add_argument("--remove", action="store_true")
    components = commands.add_parser(
        "components",
        aliases=["component"],
        help="Discover, inspect and apply typed editing components",
    )
    csub = components.add_subparsers(dest="components_action", required=True)
    clist = csub.add_parser("list", help="List component packages by intent or search")
    clist.add_argument("search", nargs="?", default="")
    clist.add_argument("--intent")
    cshow = csub.add_parser("show", help="Show component manifest, schema, presets, examples, Skill and cost")
    cshow.add_argument("component")
    cshow.add_argument(
        "--include",
        action="append",
        dest="include",
        default=None,
        help="Comma-separated fields among schema,presets,examples,skill,cost",
    )
    cschema = csub.add_parser("schema", help="Print a component's parameter schema")
    cschema.add_argument("component")
    cskill = csub.add_parser("skill", help="Print a component's SKILL.md guidance")
    cskill.add_argument("component")
    capply = csub.add_parser("apply", help="Build and apply a new or existing component instance")
    capply.add_argument("component", nargs="?", default=None)
    capply.add_argument("--instance", help="Instance ID or existing instance to reapply")
    _add_component_options(capply)
    cupdate = csub.add_parser("update", help="Rebuild an instance with new params, tokens or selection")
    cupdate.add_argument("instance")
    _add_component_options(cupdate)
    creapply = csub.add_parser("reapply", help="Rebuild an existing instance preserving manual overrides")
    creapply.add_argument("instance")
    _add_component_options(creapply)
    creset = csub.add_parser("reset", help="Regenerate owned fields, optionally limited to paths")
    creset.add_argument("instance")
    creset.add_argument("paths", nargs="*", metavar="PATH")
    _add_component_options(creset, reset_paths=True)
    cdetach = csub.add_parser("detach", help="Drop ownership while keeping generated records")
    cdetach.add_argument("instance")
    _add_component_options(cdetach)
    cdelete = csub.add_parser("delete", help="Restore owned objects and remove the instance")
    cdelete.add_argument("instance")
    _add_component_options(cdelete)
    skills = commands.add_parser(
        "skills", help="List or show bundled workflow, craft and task Skills"
    )
    ssub = skills.add_subparsers(dest="skills_action", required=True)
    slist = ssub.add_parser("list", help="List bundled Skills and their metadata")
    slist.add_argument("--kind", choices=["base", "workflow", "craft", "task"])
    sshow = ssub.add_parser("show", help="Print one Skill document")
    sshow.add_argument("name")
    brands = commands.add_parser("brands", help="List or show bundled brand style packs")
    bsub = brands.add_subparsers(dest="brands_action", required=True)
    bsub.add_parser("list", help="List brand packs")
    bshow = bsub.add_parser("show", help="Show a brand pack and resolved tokens")
    bshow.add_argument("name")
    check = commands.add_parser(
        "verify", help="Check live media against stored or recorded fingerprints"
    )
    check.add_argument("manifest", nargs="?", type=Path)
    collect = commands.add_parser("gc", help="Evict unreferenced caches or durable media")
    collect.add_argument("--dry-run", action="store_true", help="Report without deleting")
    collect.add_argument(
        "--durable",
        action="store_true",
        help="Also delete unreferenced motion-media files; referenced files stay",
    )
    commands.add_parser("show", help="Print the current project without history")
    ingest = commands.add_parser("import", help="Probe and register a local asset")
    ingest.add_argument("asset_id")
    ingest.add_argument("path", type=Path)
    captions = commands.add_parser("captions")
    captions.add_argument("action", choices=["import", "export"])
    captions.add_argument("path", type=Path)
    captions.add_argument("--sequence", default="main")
    captions.add_argument("--append", action="store_true")
    captions.add_argument("--style", default="Default")
    observe = commands.add_parser(
        "observe", help="Import, query and project timed source observations"
    )
    osub = observe.add_subparsers(dest="observe_action", required=True)
    oimport = osub.add_parser("import", help="Import JSON, SRT or VTT observations")
    oimport.add_argument("path", type=Path)
    oimport.add_argument("--asset", required=True)
    oimport.add_argument("--provider")
    oimport.add_argument("--kind", choices=["word", "speech", "beat", "shot"])
    oimport.add_argument("--append", action="store_true", help="Keep existing automatic results")
    oimport.add_argument("--expected", type=int)
    oquery = osub.add_parser("query", help="List source observations or their timeline occurrences")
    oquery.add_argument("--asset")
    oquery.add_argument("--kind", choices=["word", "speech", "beat", "shot"])
    oquery.add_argument("--include-stale", action="store_true")
    oquery.add_argument("--timeline", action="store_true")
    oquery.add_argument("--sequence", default="main")
    oquery.add_argument("--clip")
    oquery.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    analyze = commands.add_parser(
        "analyze",
        help="Detect local speech, beats, onsets, shots, words or speakers for an asset",
    )
    analyze.add_argument("asset")
    analyze.add_argument(
        "--kind",
        choices=["speech", "beats", "onsets", "shots", "words", "speakers"],
        required=True,
    )
    analyze.add_argument("--provider", help="ASR adapter for words: whisper-cli or whisper")
    analyze.add_argument("--model", help="Local ASR model file or whisper model name")
    analyze.add_argument("--executable", help="Explicit local ASR executable path")
    analyze.add_argument("--language", help="Optional ASR language code")
    analyze.add_argument("--word-timestamps", action="store_true")
    analyze.add_argument("--threads", type=int)
    analyze.add_argument("--timeout", type=float)
    analyze.add_argument("--speakers", type=int, help="Fixed speaker count for speakers")
    analyze.add_argument("--max-speakers", type=int)
    analyze.add_argument("--chunk-ms", type=int)
    analyze.add_argument("--max-gap-ms", type=int)
    analyze.add_argument("--min-turn-ms", type=int)
    analyze.add_argument("--no-cache", action="store_true")
    analyze.add_argument("--dry-run", action="store_true")
    analyze.add_argument("--expected", type=int)
    search = commands.add_parser(
        "search", help="Index local visuals or search frames and transcript spans"
    )
    ssub = search.add_subparsers(dest="search_action", required=True)
    sindex = ssub.add_parser("index", help="Build or reuse a local frame index for an asset")
    sindex.add_argument("asset")
    sindex.add_argument("--interval", default="1/2")
    sindex.add_argument("--start", default="0")
    sindex.add_argument("--end")
    sindex.add_argument("--no-cache", action="store_true")
    sindex.add_argument("--refresh", action="store_true")
    squery = ssub.add_parser("query", help="Search frames by image or spans by transcript text")
    smode = squery.add_mutually_exclusive_group(required=True)
    smode.add_argument("--image", help="Reference image inside the project directory")
    smode.add_argument("--text", help="Transcript word or phrase")
    squery.add_argument("--asset")
    squery.add_argument("--sequence", default="main")
    squery.add_argument("--interval", default="1/2")
    squery.add_argument("--threshold", type=float, default=0.6)
    squery.add_argument("--limit", type=int, default=10)
    squery.add_argument("--context", default="1")
    squery.add_argument("--no-cache", action="store_true")
    scan = commands.add_parser("ingest", help="Recursively register a local folder")
    scan.add_argument("folder", type=Path)
    scan.add_argument("--bin", default="")
    scan.add_argument("--tag", action="append", default=[])
    commands.add_parser("catalog").add_argument("search", nargs="?", default="")
    link = commands.add_parser("relink")
    link.add_argument("asset_id")
    link.add_argument("path", type=Path)
    link.add_argument("--replace", action="store_true")
    make = commands.add_parser("proxy")
    make.add_argument("asset_id")
    make.add_argument("--height", type=int, default=540)
    apply = commands.add_parser("apply", help="Commit an ordered JSON array as one edit")
    apply.add_argument("file", help="Batch path or - for stdin")
    undo = commands.add_parser("undo", help="Revert one batch")
    redo = commands.add_parser("redo", help="Restore one undone batch")
    for cmd in (ingest, apply, undo, redo, scan):
        cmd.add_argument("--expected", type=int, help="Reject stale revisions")
    sync = commands.add_parser("sync", help="Find camera offsets in seconds")
    sync.add_argument("master")
    sync.add_argument("angles", nargs="+")
    sync.add_argument("--by", choices=["audio", "timecode"], default="audio")
    mc = commands.add_parser("multicam", help="Commit a camera switch list or monitor grid")
    mc.add_argument("file", type=Path)
    track = commands.add_parser("track-region", help="Propose editable mask keys")
    track.add_argument("track")
    track.add_argument("clip_id")
    track.add_argument("box", nargs=4, type=float)
    track.add_argument("--sequence", default="main")
    track.add_argument("--start", type=int)
    track.add_argument("--end", type=int)
    track.add_argument("--step", type=int, default=3)
    track.add_argument(
        "--weighting",
        choices=("uniform", "center", "histogram"),
        default="uniform",
        help="Feature displacement weighting policy",
    )
    track.add_argument(
        "--scale",
        action="store_true",
        help="Estimate scale and emit editable mask_w/mask_h keys",
    )
    track.add_argument(
        "--resume-at",
        dest="resume_at",
        nargs="+",
        action="append",
        metavar="FRAME",
        help="Resume anchor FRAME [X Y W H]; repeat for multiple anchors",
    )
    review = commands.add_parser("inspect")
    review.add_argument("kind", choices=["peek", "sheet", "scopes", "listen", "measure"])
    review.add_argument("output", nargs="?", type=Path)
    review.add_argument("--solo")
    inspect = commands.add_parser(
        "plan", help="Resolve visible clips and audio without rendering"
    )
    export = commands.add_parser(
        "render", help="Render an MP4 without overwriting an existing file"
    )
    export.add_argument("output", type=Path)
    preview = commands.add_parser(
        "preview", help="Render with proxies and a reusable region cache"
    )
    preview.add_argument("output", type=Path)
    for cmd in (export, preview):
        cmd.add_argument(
            "--progress",
            action="store_true",
            help="Write JSON-lines render progress to stderr",
        )
        cmd.add_argument(
            "--segmented",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Use per-segment hybrid rendering (auto when omitted)",
        )
        cmd.add_argument(
            "--segment-cache",
            action="store_true",
            help="Reuse safe finished segments from the content-addressed cache",
        )
    viewer = commands.add_parser(
        "view", help="Create an offline timeline viewer with a preview MP4"
    )
    viewer.add_argument("output", type=Path)
    for cmd in (inspect, export, preview, review, viewer):
        cmd.add_argument(
            "--overwrite",
            action="store_true",
            help="Replace an existing output file atomically",
        )
        cmd.add_argument("--sequence", default="main")
        cmd.add_argument(
            "--range",
            dest="window",
            nargs=2,
            metavar=("START", "END"),
            help="Half-open range in frames, seconds, timecode or @marker",
        )
    return parser


def _progress_printer():
    last_phase = None
    last_step = -1
    interval = 0

    def callback(info):
        nonlocal last_phase, last_step, interval
        total = info["total"]
        step = max(1, total // 20) if total else 1
        if total != interval:
            interval = total
        rendered = info["rendered"]
        bucket = rendered // step
        if info["phase"] != last_phase or bucket != last_step or rendered == total:
            last_phase = info["phase"]
            last_step = bucket
            print(json.dumps(info), file=sys.stderr, flush=True)

    return callback


def _execute(args: argparse.Namespace) -> dict:
    if args.command == "schema":
        from .edit import Batch

        return Batch.json_schema()
    from .store import Store

    store = Store(args.project)
    match args.command:
        case "delivery":
            from . import delivery

            return delivery.execute(store, args)
        case "desk":
            from . import desk

            return desk.execute(store, args)
        case "moments" | "repair" | "typography":
            from . import editorial_cli

            return editorial_cli.execute(store, args)
        case "handoff":
            from . import handoff

            return handoff.execute(store, args)
        case "interchange":
            from . import interchange

            return interchange.execute(store, args)
        case "motion":
            from . import motion

            return motion.execute(store, args)
        case "scoring":
            from .scoring import cli as scoring_cli

            return scoring_cli.execute(store, args)
        case "live":
            from . import live

            return live.execute(store, args)
        case "release":
            from . import packaging

            return packaging.execute(store, args)
        case "player":
            from . import player

            return player.execute(store, args)
        case "tune":
            from . import tune

            return tune.execute(store, args)
        case "worker":
            from . import workers

            return workers.execute(store, args)
        case "init":
            from .model import Project, Sequence

            seq = Sequence(id="main", fps=args.fps, width=args.width, height=args.height)
            project = store.create(Project(sequences=[seq]))
        case "show":
            return store.load().model_dump(mode="json")
        case "gc":
            from .cache import gc

            return gc(store, dry_run=args.dry_run, durable=args.durable)
        case "manifest":
            from .manifest import record_manifest, source_manifest
            from .timing import FrameRange

            project = store.load()
            window = None
            if args.window:
                sequence = project.sequence(args.sequence)
                window = FrameRange(
                    start=sequence.resolve_time(args.window[0]),
                    end=sequence.resolve_time(args.window[1]),
                )
            report = source_manifest(
                project,
                store.path.parent,
                sequence=args.sequence,
                selection=window,
                name=args.name,
            )
            if args.output:
                recorded = record_manifest(report, args.output, overwrite=args.overwrite)
                return {"revision": project.revision, "manifest": report, **recorded}
            return report
        case "portable":
            from .manifest import portable_project, write_project

            project = store.load()
            saved, report = portable_project(project, store.path.parent, args.output)
            write_project(saved, args.output, overwrite=args.overwrite)
            return report
        case "compare":
            from .compare import compare as build_compare
            from .timing import FrameRange

            project = store.load()
            window = None
            if args.window:
                sequence = project.sequence(args.sequence)
                window = FrameRange(
                    start=sequence.resolve_time(args.window[0]),
                    end=sequence.resolve_time(args.window[1]),
                )
            return build_compare(
                store,
                args.output,
                args.a,
                args.b,
                sequence=args.sequence,
                window=window,
                blind=args.blind,
                seed=args.seed,
                gain_match=args.gain_match,
                wipe=args.wipe,
                overwrite=args.overwrite,
            )
        case "cost":
            from .compare import resolve_variant
            from .cost import change_report
            from .timing import FrameRange

            before_project, _ = resolve_variant(store, args.before)
            after_project, _ = resolve_variant(store, args.after)
            window = None
            if args.window:
                sequence = after_project.sequence(args.sequence)
                window = FrameRange(
                    start=sequence.resolve_time(args.window[0]),
                    end=sequence.resolve_time(args.window[1]),
                )
            report = change_report(
                before_project,
                after_project,
                store.path.parent,
                sequence=args.sequence,
                window=window,
            )
            return {"before": args.before, "after": args.after, **report}
        case "branch":
            action = args.branch_action
            if action == "create":
                branch = store.create_branch(args.name, expected=args.expected)
                return {"branch": args.name, "revision": branch.revision}
            if action == "list":
                return {
                    "branches": [
                        {"name": name, "revision": project.revision}
                        for name, project in sorted(store.branches().items())
                    ]
                }
            if action == "show":
                return store.branch(args.name).model_dump(mode="json")
            if action == "delete":
                revision = store.branch_delete(args.name)
                return {"removed": args.name, "revision": revision}
            if action == "apply":
                from .edit import Batch

                data = sys.stdin.read() if args.file == "-" else Path(args.file).read_bytes()
                project = store.branch_commit(
                    args.name, *Batch.validate_json(data), expected=args.expected
                )
                return {"branch": args.name, "revision": project.revision}
            project = store.promote(args.name, expected=args.expected, remove=args.remove)
            return {"branch": args.name, "revision": project.revision}
        case "components" | "component":
            from .components import (
                Registry,
                get_component,
                list_components,
                plan_component,
            )

            action = args.components_action
            if action == "list":
                return {
                    "components": list_components(
                        store.path.parent, args.search, args.intent
                    )
                }
            if action == "show":
                include = None
                if args.include:
                    include = [
                        item.strip()
                        for group in args.include
                        for item in group.split(",")
                        if item.strip()
                    ]
                return get_component(args.component, store.path.parent, include)
            if action == "schema":
                detail = get_component(args.component, store.path.parent, ["schema"])
                return {
                    "id": detail["id"],
                    "version": detail["version"],
                    "schema": detail["schema"],
                }
            if action == "skill":
                registry = Registry(store.path.parent)
                return {
                    "id": args.component,
                    "skill": registry.skill(args.component),
                }
            project = store.load()
            if args.expected is not None and project.revision != args.expected:
                from .store import ConflictError

                raise ConflictError(
                    f"Expected revision {args.expected}, found {project.revision}"
                )
            if action == "apply":
                edit = _component_edit(
                    args,
                    project,
                    action="apply",
                    component=args.component,
                    instance=args.instance,
                )
            elif action in ("update", "reapply"):
                edit = _component_edit(
                    args, project, action=action, instance=args.instance
                )
            elif action == "reset":
                if args.paths and not args.reset_paths:
                    args.reset_paths = list(args.paths)
                elif args.paths and args.reset_paths:
                    raise ValueError(
                        "Pass reset paths either positionally or with --reset, not both"
                    )
                edit = _component_edit(
                    args, project, action="reset", instance=args.instance
                )
            elif action in ("detach", "delete"):
                edit = _component_edit(
                    args, project, action=action, instance=args.instance
                )
            else:
                raise ValueError(f"Unknown component action: {action}")
            if args.dry_run:
                planned = plan_component(project, store.path.parent, edit)
                return {
                    "revision": project.revision,
                    "dry_run": True,
                    "changed": planned.project != project,
                    **planned.report,
                }
            _, report = store.commit_component(edit, expected=args.expected)
            return report
        case "skills":
            from .skills import get_skill, list_skills

            if args.skills_action == "list":
                return {"skills": list_skills(args.kind)}
            return get_skill(args.name)
        case "brands":
            from .brands import describe_brand, list_brands

            root = store.path.parent
            if args.brands_action == "list":
                return {"brands": list_brands(root)}
            return describe_brand(args.name, root)
        case "verify":
            import json

            from .manifest import verify

            project = store.load()
            data = None
            if args.manifest:
                data = json.loads(args.manifest.read_text(encoding="utf8"))
            return verify(project, store.path.parent, data)
        case "import":
            from .edit import Register
            from .media import probe

            asset = probe(args.asset_id, args.path)
            project = store.commit(Register(asset=asset), expected=args.expected)
            return {"revision": project.revision, "asset": asset.model_dump(mode="json")}
        case "captions":
            from .captions import encode, read_cues
            from .edit import Captions

            project = store.load()
            seq = project.sequence(args.sequence)
            if args.action == "import":
                op = Captions(
                    sequence=seq.id,
                    cues=read_cues(args.path, seq, args.style),
                    append=args.append,
                )
                project = store.commit(op, expected=project.revision)
            else:
                data = encode(seq, args.path.suffix[1:].lower(), root=store.path.parent)
                with args.path.open("x", encoding="utf8") as out:
                    out.write(data)
            return {"revision": project.revision, "cues": len(project.sequence(seq.id).cues)}
        case "observe":
            from .analysis import import_observations
            from .edit import AnalysisEdit
            from .observations import query_observations, timeline_observations
            from .timing import FrameRange

            project = store.load()
            if args.observe_action == "import":
                report = import_observations(
                    project,
                    store.path.parent,
                    args.path,
                    args.asset,
                    provider=args.provider,
                    kind=args.kind,
                    replace=not args.append,
                )
                operations = [AnalysisEdit.model_validate(op) for op in report["operations"]]
                if operations:
                    project = store.commit(*operations, expected=args.expected)
                return {"revision": project.revision, **report}
            if args.timeline:
                seq = project.sequence(args.sequence)
                window = None
                if args.window:
                    window = FrameRange(
                        start=seq.resolve_time(args.window[0]),
                        end=seq.resolve_time(args.window[1]),
                    )
                return timeline_observations(
                    project,
                    sequence=args.sequence,
                    window=window,
                    asset=args.asset,
                    kind=args.kind,
                    clip_id=args.clip,
                    include_stale=args.include_stale,
                )
            return query_observations(
                project,
                asset=args.asset,
                kind=args.kind,
                include_stale=args.include_stale,
            )
        case "analyze":
            from .analysis import analyze_asset
            from .edit import AnalysisEdit

            project = store.load()
            options = {}
            for name in (
                "provider",
                "model",
                "executable",
                "language",
                "threads",
                "timeout",
                "speakers",
                "max_speakers",
                "chunk_ms",
                "max_gap_ms",
                "min_turn_ms",
            ):
                value = getattr(args, name, None)
                if value is not None:
                    options[name] = value
            if args.word_timestamps:
                options["word_timestamps"] = True
            report = analyze_asset(
                project,
                store.path.parent,
                args.asset,
                args.kind,
                cache=not args.no_cache,
                **options,
            )
            if not args.dry_run:
                operation = AnalysisEdit.model_validate(report["operations"][0])
                project = store.commit(operation, expected=args.expected)
                report["revision"] = project.revision
            return report
        case "search":
            from .search import build_index, query_search

            project = store.load()
            if args.search_action == "index":
                return build_index(
                    project,
                    store.path.parent,
                    args.asset,
                    interval=args.interval,
                    start=args.start,
                    end=args.end,
                    cache=not args.no_cache,
                    refresh=args.refresh,
                )
            return query_search(
                project,
                store.path.parent,
                sequence=args.sequence,
                image=args.image,
                text=args.text,
                asset_id=args.asset,
                interval=args.interval,
                threshold=args.threshold,
                limit=args.limit,
                context=args.context,
                cache=not args.no_cache,
            )
        case "catalog":
            from .library import catalog

            return catalog(store.load(), store.path.parent, args.search)
        case "ingest":
            from .library import ingest

            edits = ingest(args.folder, bin=args.bin, tags=tuple(args.tag))
            project = store.commit(*edits, expected=args.expected)
            return {"revision": project.revision, "ids": [e.asset.id for e in edits]}
        case "relink" | "proxy":
            from .library import proxy, relink

            old = store.load()
            asset = old.asset(args.asset_id)
            edit = (
                proxy(asset, store.path.parent, args.height)
                if args.command == "proxy"
                else relink(asset, args.path, replace=args.replace)
            )
            project = store.commit(edit, expected=old.revision)
            return {"revision": project.revision, "asset": edit.asset.model_dump(mode="json")}
        case "apply":
            from .edit import Batch

            data = sys.stdin.read() if args.file == "-" else Path(args.file).read_bytes()
            project = store.commit(*Batch.validate_json(data), expected=args.expected)
        case "undo":
            project = store.undo(expected=args.expected)
        case "redo":
            project = store.redo(expected=args.expected)
        case "sync":
            from .multicam import sync

            return sync(store.load(), store.path.parent, args.master, args.angles, args.by)
        case "multicam":
            from .multicam import Multicam

            project = store.load()
            config = Multicam.model_validate_json(args.file.read_bytes())
            project = store.commit(*config.edits(project), expected=project.revision)
        case "track-region":
            from .tracking import track_region

            return track_region(
                store.load(),
                store.path.parent,
                args.sequence,
                args.track,
                args.clip_id,
                args.box,
                args.start,
                args.end,
                args.step,
                weighting=args.weighting,
                scale=args.scale,
                resume_at=args.resume_at,
            )
        case "view" | "inspect" | "plan" | "render" | "preview":
            from .timing import FrameRange

            project = store.load()
            window = None
            if args.window:
                sequence = project.sequence(args.sequence)
                window = FrameRange(
                    start=sequence.resolve_time(args.window[0]),
                    end=sequence.resolve_time(args.window[1]),
                )
            if args.command == "view":
                from .viewer import view

                return view(
                    project,
                    args.sequence,
                    args.output,
                    store.path.parent,
                    window,
                    overwrite=args.overwrite,
                )
            if args.command == "inspect":
                from .inspection import inspect

                return inspect(
                    project,
                    store.path.parent,
                    args.kind,
                    args.output,
                    args.sequence,
                    window,
                    args.solo,
                    overwrite=args.overwrite,
                )
            if args.command == "plan":
                from .plan import plan

                resolved = plan(project.sequence(args.sequence), window)
                return {"revision": project.revision, "plan": resolved.model_dump(mode="json")}
            from .media import render

            stats = {}
            callback = _progress_printer() if args.progress else None
            resolved = render(
                project,
                args.sequence,
                args.output,
                root=store.path.parent,
                window=window,
                preview=args.command == "preview",
                stats=stats,
                overwrite=args.overwrite,
                progress=callback,
                segmented=args.segmented,
                segment_cache=getattr(args, "segment_cache", False),
            )
            result = {
                "revision": project.revision,
                "output": str(args.output),
                "frames": resolved.window.length,
                "cache": stats,
            }
            if "segments" in stats:
                result["segment_mode"] = stats.pop("mode")
                result["segments"] = stats.pop("segments")
            return result
    return {"revision": project.revision}


def _fast_command(argv: list[str] | None):
    values = list(sys.argv[1:] if argv is None else argv)
    commands = ("schema", "mcp")
    if len(values) == 1 and values[0] in commands:
        return values[0], Path("project.osc.json")
    if len(values) == 3 and values[0] in ("-p", "--project") and values[2] in commands:
        return values[2], Path(values[1])
    if (
        len(values) == 2
        and values[1] in commands
        and values[0].startswith("--project=")
    ):
        return values[1], Path(values[0].split("=", 1)[1])
    return None


def main(argv: list[str] | None = None) -> int:
    fast = _fast_command(argv)
    if fast is not None and fast[0] == "schema":
        from .edit import Batch

        print(json.dumps(Batch.json_schema(), ensure_ascii=False))
        return 0
    if fast is not None and fast[0] == "mcp":
        from .server import serve
        from .store import Store

        serve(Store(fast[1])).run(transport="stdio")
        return 0
    args = _parser().parse_args(argv)
    try:
        result = _execute(args)
    except (ValueError, OSError) as exc:
        from .store import ConflictError

        code = "revision_conflict" if isinstance(exc, ConflictError) else "command_failed"
        print(json.dumps({"error": code, "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
