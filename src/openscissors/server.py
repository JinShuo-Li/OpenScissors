"""Project-bound stdio bridge. No shell, script evaluation or network listener."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from threading import Event, Lock
from typing import Any, Literal
from uuid import uuid4

from filelock import FileLock
from mcp.server.fastmcp import FastMCP

from .timing import FrameRange


class _LazyModule:
    __slots__ = ("_name", "_module")

    def __init__(self, name: str):
        self._name = name
        self._module = None

    def __getattr__(self, attribute: str):
        module = self._module
        if module is None:
            module = importlib.import_module(self._name, __package__)
            self._module = module
        return getattr(module, attribute)


def _lazy(name: str) -> _LazyModule:
    return _LazyModule(name)


View = Literal["plan", "peek", "sheet", "scopes", "listen", "measure"]
delivery = _lazy(".delivery")
handoff = _lazy(".handoff")
interchange = _lazy(".interchange")
packaging = _lazy(".packaging")
player = _lazy(".player")
workers = _lazy(".workers")
analysis = _lazy(".analysis")
brands = _lazy(".brands")
components = _lazy(".components")
edit_ops = _lazy(".edit")
library = _lazy(".library")
media = _lazy(".media")
multicam = _lazy(".multicam")
observations = _lazy(".observations")
providers = _lazy(".providers")
scene_patch = _lazy(".scene.patch")
scene_remotion = _lazy(".scene.remotion")
scene_render = _lazy(".scene.render")
scene_schema = _lazy(".scene.schema")
scene_evaluate = _lazy(".scene.evaluate")
scoring_audio_io = _lazy(".scoring.audio_io")
scoring_clock = _lazy(".scoring.clock")
scoring_exercises = _lazy(".scoring.exercises")
scoring_instruments = _lazy(".scoring.instruments")
scoring_models = _lazy(".scoring.models")
scoring_one_clock = _lazy(".scoring.one_clock")
scoring_performance = _lazy(".scoring.performance")
scoring_render = _lazy(".scoring.render")
scoring_studio = _lazy(".scoring.studio")
skills_module = _lazy(".skills")
tracking = _lazy(".tracking")


def _schema(operation):
    schema = edit_ops.Batch.json_schema()
    if not operation:
        return sorted(schema["items"]["discriminator"]["mapping"])
    ref = schema["items"]["discriminator"]["mapping"].get(operation)
    if not ref:
        raise ValueError("Unknown operation")
    defs = {}

    def visit(node):
        if isinstance(node, dict):
            if "$ref" in node:
                key = node["$ref"].split("/")[-1]
                if key not in defs:
                    defs[key] = schema["$defs"][key]
                    visit(defs[key])
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit({"$ref": ref})
    return {"$ref": ref, "$defs": defs}


def _preload_windows_native_runtime() -> None:
    # Windows native DLL initialization (NumPy/OpenCV) can deadlock while the
    # MCP stdio reader thread is blocked on stdin; load it before anyio starts.
    if sys.platform != "win32":
        return
    for name in (
        "numpy",
        "cv2",
        "av",
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.ImageFilter",
        "PIL.ImageFont",
        "PIL.ImageOps",
    ):
        importlib.import_module(name)


def serve(store):
    _preload_windows_native_runtime()
    app = FastMCP("OpenScissors")
    root = store.path.parent
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openscissors")
    tasks = {}
    guard = Lock()
    instrument_index_cache = None

    def instruments_index():
        nonlocal instrument_index_cache
        if instrument_index_cache is None:
            instrument_index_cache = scoring_instruments.build_default_index()
        return instrument_index_cache

    def local(name):
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Expected a path inside the project directory")
        return path

    def scoped(candidate):
        for asset in candidate.assets:
            if asset.path:
                local(asset.path)
            if asset.card:
                for line in asset.card.lines:
                    if line.font_file:
                        local(line.font_file)
        for seq in candidate.sequences:
            for style in seq.styles:
                if style.font_file:
                    local(style.font_file)
            for track in seq.tracks:
                for clip in track.clips:
                    if lut := clip.picture.grade.lut:
                        local(lut)

    def scene_target(spec: str, base: Path) -> tuple[Any, Path]:
        if not isinstance(spec, str) or not spec:
            raise ValueError("Scene path or id is required")
        candidates = [(base / spec).resolve()]
        root_candidate = (root / spec).resolve()
        if root_candidate not in candidates:
            candidates.append(root_candidate)
        for candidate in candidates:
            if not candidate.is_relative_to(root):
                raise ValueError("Expected a path inside the project directory")
            if candidate.is_file():
                return scene_schema.load_scene(candidate), candidate
        registry = scene_schema.SceneRegistry([base])
        matches = [
            item for item in registry.scan() if item.id == spec and item.error is None
        ]
        if not matches:
            raise FileNotFoundError(f"Scene not found: {spec}")
        if len(matches) > 1:
            raise ValueError(f"Ambiguous scene ID: {spec}")
        path = (base / matches[0].path).resolve()
        return scene_schema.load_scene(path), path

    def scene_render_payload(result) -> dict[str, Any]:
        return {
            "output": str(result.path),
            "kind": result.kind,
            "frames": result.frames,
            "width": result.width,
            "height": result.height,
            "fps": str(result.fps),
            "alpha": result.alpha,
            "codec": result.codec,
            "bytes": result.bytes,
            "files": list(result.files),
            "warnings": list(result.warnings),
            "report": result.report,
        }

    def reject_json_constant(value: str) -> Any:
        raise ValueError(f"Non-finite JSON value is not allowed: {value}")

    def patch_json_document(document: Any, path: str, value: Any) -> None:
        tokens = scene_patch.parse_path(path)
        node = document
        for token in tokens[:-1]:
            if isinstance(token, int):
                if not isinstance(node, list) or token < 0 or token >= len(node):
                    raise ValueError(f"Index {token} is out of range")
                node = node[token]
            else:
                if not isinstance(node, dict) or token not in node:
                    raise ValueError(f"Unknown field: {token}")
                node = node[token]
        last = tokens[-1]
        if isinstance(last, int):
            if not isinstance(node, list) or last < 0 or last >= len(node):
                raise ValueError(f"Index {last} is out of range")
            node[last] = copy.deepcopy(value)
        else:
            if not isinstance(node, dict) or last not in node:
                raise ValueError(f"Unknown field: {last}")
            node[last] = copy.deepcopy(value)

    def load_score_source(opts: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
        score_value = opts.get("score")
        exercise = opts.get("exercise")
        performance_value = opts.get("performance")
        if "style" in opts:
            if any(value is not None for value in (score_value, exercise, performance_value)):
                raise ValueError("A style generates its own score and performance")
            style = opts["style"]
            bars = opts.get("style_bars", 8)
            seed = opts.get("seed", 0)
            score, perf = scoring_studio.style_score(style, bars, opts.get("bpm"), seed)
            return score, perf, {
                "kind": "style", "style": style, "bars": bars, "seed": seed,
                "bpm": opts.get("bpm") or scoring_studio.STYLES[style]["bpm"],
            }
        if score_value is not None and exercise is not None:
            raise ValueError("Specify either score or exercise, not both")
        if score_value is not None:
            if not isinstance(score_value, str) or not score_value:
                raise ValueError("Score path must be a project-relative string")
            score_path = local(score_value)
            if not score_path.is_file():
                raise FileNotFoundError(f"Score file not found: {score_value}")
            score = scoring_models.Score.model_validate(
                json.loads(
                    score_path.read_text(encoding="utf8"),
                    parse_constant=reject_json_constant,
                )
            )
            default_performance = scoring_models.Performance(
                id=f"perf-{score.id}", score_id=score.id
            )
            meta: dict[str, Any] = {
                "kind": "score",
                "score": score_path.relative_to(root).as_posix(),
            }
        else:
            name = exercise if exercise is not None else "dry-piano"
            if not isinstance(name, str) or not name.strip():
                raise ValueError("exercise must be a nonempty string")
            normalized = name.strip().lower()
            if normalized == "one-clock":
                score = scoring_one_clock.build_original_score()
                default_performance = scoring_performance.generate_performance(
                    score, performance_id="perf-one-clock"
                )
            else:
                builders = {
                    "dry-piano": scoring_exercises.build_dry_piano_cue,
                    "dry-piano-cue": scoring_exercises.build_dry_piano_cue,
                    "string-phrase": scoring_exercises.build_string_phrase,
                    "drum-pattern": scoring_exercises.build_drum_pattern,
                    "loop-bars": scoring_exercises.build_loop_bars,
                }
                builder = builders.get(normalized)
                if builder is None:
                    raise ValueError(f"Unknown scoring exercise: {name}")
                score, default_performance = builder()
            meta = {"kind": "exercise", "exercise": normalized}
        if performance_value is not None:
            if not isinstance(performance_value, str) or not performance_value:
                raise ValueError("Performance path must be a project-relative string")
            performance_path = local(performance_value)
            if not performance_path.is_file():
                raise FileNotFoundError(
                    f"Performance file not found: {performance_value}"
                )
            performance = scoring_models.Performance.model_validate(
                json.loads(
                    performance_path.read_text(encoding="utf8"),
                    parse_constant=reject_json_constant,
                )
            )
            if performance.score_id != score.id:
                raise ValueError("Performance score_id does not match the selected score")
            meta["performance"] = performance_path.relative_to(root).as_posix()
        else:
            performance = default_performance
        return score, performance, meta

    def rational_option(opts: dict[str, Any], key: str):
        value = opts.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"Scoring option {key} must be a rational string or number")
        try:
            return Fraction(str(value).strip())
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"Invalid rational scoring option {key}: {value!r}") from exc

    def score_int_option(
        opts: dict[str, Any], key: str, default=None, *, minimum=None
    ):
        value = opts.get(key, default)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Scoring option {key} must be an integer")
        if minimum is not None and value < minimum:
            raise ValueError(f"Scoring option {key} must be at least {minimum}")
        return value

    def score_plan_from_options(score: Any, performance: Any, opts: dict[str, Any]):
        include_worker = opts.get("include_worker", True)
        if not isinstance(include_worker, bool):
            raise ValueError("Scoring option include_worker must be a boolean")
        plan_id = opts.get("plan_id")
        if plan_id is not None and (not isinstance(plan_id, str) or not plan_id):
            raise ValueError("Scoring option plan_id must be a nonempty string")
        worker_buffer = score_int_option(opts, "worker_buffer", minimum=16)
        return scoring_render.build_render_plan(
            score,
            performance,
            plan_id=plan_id or f"plan-{score.id}",
            fps=rational_option(opts, "fps"),
            sample_rate=score_int_option(opts, "sample_rate", minimum=1),
            resolution=score_int_option(opts, "resolution", minimum=1),
            start_sample=score_int_option(opts, "start_sample", minimum=0),
            end_sample=score_int_option(opts, "end_sample", minimum=1),
            start_position=rational_option(opts, "start_position"),
            end_position=rational_option(opts, "end_position"),
            preroll_samples=score_int_option(opts, "preroll_samples", minimum=0),
            include_worker=include_worker,
            worker_buffer_size=worker_buffer if worker_buffer is not None else 256,
        )

    def score_plan_summary(plan: Any) -> dict[str, Any]:
        return {
            "plan_id": plan.id,
            "score_id": plan.score_id,
            "performance_id": plan.performance_id,
            "sample_rate": plan.sample_rate,
            "fps": str(plan.fps),
            "resolution": plan.resolution,
            "cue_length_samples": plan.cue_length_samples,
            "start_sample": plan.start_sample,
            "end_sample": plan.end_sample,
            "preroll_start_sample": plan.preroll_start_sample,
            "expanded_length": str(plan.expanded_length),
            "events": len(plan.events),
            "instruments": [
                {
                    "voice": item.voice,
                    "instrument": item.instrument,
                    "engine": item.engine,
                    "source": item.source,
                    "available": item.available,
                    "unavailable_articulations": list(
                        item.unavailable_articulations
                    ),
                }
                for item in plan.instruments
            ],
            "seek": plan.seek.model_dump(mode="json"),
            "missing_packs": list(plan.missing_packs),
            "substitutions": [
                item.model_dump(mode="json") for item in plan.substitutions
            ],
            "nondeterministic": list(plan.nondeterministic),
            "worker": plan.worker.model_dump(mode="json") if plan.worker else None,
            "diagnostics": [item.model_dump(mode="json") for item in plan.diagnostics],
            "stems": [item.model_dump(mode="json") for item in plan.stems],
            "bus_timing": [item.model_dump(mode="json") for item in plan.bus_timing],
            "compensations": [
                item.model_dump(mode="json") for item in plan.compensations
            ],
            "session_id": plan.session.id,
            "session_buses": len(plan.session.buses),
        }

    @app.tool()
    def discover(
        operation: str | None = None,
        component: str | None = None,
        include: list[str] | None = None,
        intent: str | None = None,
        skill: str | None = None,
        brand: str | None = None,
    ) -> dict[str, Any]:
        """List edit operations, components, editorial Skills and motion/scoring inventories, or fetch one operation schema, component detail (schema, presets, examples, Skill and cost on demand), workflow Skill body or brand pack."""
        scene_inventory = scene_remotion.load_inventory()
        base = {
            "operations": _schema(operation),
            "time": "Half-open sequence frames, rational source seconds",
            "review": ["plan", "peek", "sheet", "scopes", "listen", "measure"],
            "observations": ["word", "speech", "beat", "shot"],
            "analysis": ["speech", "beats", "onsets", "shots", "words", "speakers"],
            "providers": providers.available_providers(),
            "search": ["index", "image", "text"],
            "skills": skills_module.list_skills(),
            "brands": brands.list_brands(root),
            "interchange": {
                "formats": interchange.FORMAT_VERSION,
                "loss_report": interchange.LOSS_REPORT_FORMAT,
            },
            "delivery": {
                "format": delivery.DELIVERY_FORMAT,
                "archives": sorted(delivery.ARCHIVE_FORMATS),
            },
            "workers": {
                "protocol": workers.PROTOCOL_VERSION,
                "job": workers.JOB_FORMAT,
                "worker": workers.WORKER_FORMAT,
                "adapter": workers.ADAPTER_CONTRACT,
            },
            "player": {
                "format": player.PLAYER_FORMAT,
                "version": player.PLAYER_VERSION,
                "manifest": player.MANIFEST_FORMAT,
            },
            "release": {
                "format": packaging.RELEASE_FORMAT,
                "archives": sorted(packaging.ARCHIVE_FORMATS),
            },
            "handoff": {
                "format": handoff.HANDOFF_FORMAT,
                "preflight": handoff.PREFLIGHT_FORMAT,
                "verify": handoff.VERIFY_FORMAT,
                "relink": handoff.RELINK_FORMAT,
                "rebuild": handoff.REBUILD_FORMAT,
                "notice": handoff.NOTICE_FORMAT,
                "audit": handoff.AUDIT_FORMAT,
                "policies": list(handoff.POLICIES),
            },
            "motion": {
                "scene_schema_version": scene_schema.SCHEMA_VERSION,
                "remotion": {
                    "pinned_version": scene_remotion.REMOTION_VERSION,
                    "inventory_id": scene_inventory.get("inventory_id"),
                    "pinned_release": scene_inventory.get("pinned_release"),
                    "counts": scene_remotion.inventory_counts(scene_inventory),
                    "families": sorted(scene_inventory["families"]),
                    "surfaces": list(scene_inventory["surfaces"]),
                    "exclusions": list(scene_inventory.get("exclusions", [])),
                },
            },
            "scoring": {
                "formats": {
                    "score": "openscissors.score/1",
                    "performance": "openscissors.performance/1",
                    "render_plan": "openscissors.scoring.render_plan/1",
                    "session": "openscissors.scoring.session/1",
                    "document": "openscissors.scoring.document/1",
                    "render_report": "openscissors.scoring.render_report/1",
                    "worker_protocol": "openscissors.scoring.audio-worker/1",
                    "adapter_protocol": scoring_instruments.ADAPTER_PROTOCOL,
                    "edit_view": "openscissors.scoring.edit_view/1",
                    "links": "openscissors.scoring.links/1",
                    "bar_revision": "openscissors.scoring.bar_revision/1",
                    "hit_refit": "openscissors.scoring.hit_refit/1",
                    "lock_choice": "openscissors.scoring.lock_choice/1",
                    "audition_inventory": "openscissors.scoring.audition_inventory/1",
                },
                "instruments": instruments_index().summary(),
                "palette": scoring_studio.catalog(),
                "exercises": scoring_exercises.exercise_catalog(),
                "one_clock": {
                    "bars": scoring_one_clock.ORIGINAL_BARS,
                    "fps": str(scoring_one_clock.FPS),
                    "sample_rate": scoring_one_clock.SAMPLE_RATE,
                    "bpm": str(scoring_one_clock.BPM),
                    "bar9_frame": scoring_one_clock.BAR9_FRAME,
                    "bar9_sample": scoring_one_clock.BAR9_SAMPLE,
                    "cut_shift_frames": scoring_one_clock.CUT_SHIFT_FRAMES,
                    "new_hit_frame": scoring_one_clock.NEW_HIT_FRAME,
                    "new_hit_sample": scoring_one_clock.NEW_HIT_SAMPLE,
                    "endpoint_frame": scoring_one_clock.ENDPOINT_FRAME,
                    "endpoint_sample": scoring_one_clock.ENDPOINT_SAMPLE,
                },
            },
        }
        if component:
            detail = components.get_component(component, root, include)
            result = {**base, **detail, "component": detail}
            if skill:
                result["workflow_skill"] = skills_module.get_skill(skill)
            if brand:
                result["brand_pack"] = brands.describe_brand(brand, root)
            return result
        if skill:
            return {**base, "skill": skills_module.get_skill(skill)}
        if brand:
            return {**base, "brand": brands.describe_brand(brand, root)}
        return {**base, "components": components.list_components(root, intent=intent)}

    @app.tool()
    def query(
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
        project = store.load()
        opts = options or {}
        if kind == "moments":
            from . import moments as editorial_moments
            from .repair import inspect_repair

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
                    project, root, frame, opts["region"], sequence=seq_name
                )
            elif action == "select":
                source = opts.get("source")
                if source is not None and (
                    not isinstance(source, (list, tuple)) or len(source) != 2
                ):
                    raise ValueError("Moments select source must be a two-item list")
                data = editorial_moments.select(
                    project,
                    root,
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
                    root,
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
            from . import typography as editorial_typography

            action = opts.get("action", "find")
            seq_name = opts.get("sequence", sequence)
            if not isinstance(seq_name, str) or not seq_name:
                raise ValueError("Typography sequence must be a non-empty string")
            if action == "find":
                data = editorial_typography.find_typography(
                    project,
                    root,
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
                    root=root,
                    font_index=font_index,
                    fallbacks=fallbacks,
                )
            elif action in ("rasterizer_status", "rasterizer-status"):
                data = editorial_typography.rasterizer_status()
            elif action in ("svg_requirements", "svg-requirements"):
                svg = opts.get("svg")
                if not isinstance(svg, str) or not svg:
                    raise ValueError("Typography svg_requirements requires options.svg")
                target = svg if svg.lstrip().startswith("<") else str(local(svg))
                data = editorial_typography.svg_requirements(target, root)
            elif action == "styles":
                data = editorial_typography.load_title_styles(root)
            elif action in ("get_style", "style"):
                name = opts.get("name")
                if not isinstance(name, str) or not name:
                    raise ValueError("Typography get_style requires options.name")
                data = editorial_typography.get_title_style(root, name).model_dump(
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
            target = local(raw_target)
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
                bundle_root = local(raw_root) if raw_root is not None else None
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
                    search_roots=[local(item) for item in raw_search],
                    resolve={
                        key: local(value) for key, value in raw_resolve.items()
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
            from .compare import resolve_variant
            from .cost import change_report

            before_spec = opts.get("before", "current")
            after_spec = opts.get("after", "current")
            if not isinstance(before_spec, str) or not isinstance(after_spec, str):
                raise ValueError("Cost before/after must be variant strings")
            before_project, _ = resolve_variant(store, before_spec)
            after_project, _ = resolve_variant(store, after_spec)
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
                    root,
                    sequence=seq_name,
                    window=win,
                ),
            }
        elif kind == "branches":
            name = opts.get("name")
            if name:
                data = {"branch": store.branch(name).model_dump(mode="json")}
            else:
                data = {
                    "branches": [
                        {"name": key, "revision": value.revision}
                        for key, value in sorted(store.branches().items())
                    ]
                }
        elif kind == "catalog":
            data = library.catalog(project, root, search)
        elif kind == "sequence":
            seq = project.sequence(sequence)
            data = {"sequence": seq.model_dump(mode="json"), "orphans": seq.orphans}
        elif kind == "probe":
            op = edit_ops.Register(asset=media.probe(opts["asset_id"], local(opts["path"])))
            data = {"operations": [op.model_dump(mode="json")]}
        elif kind == "sync":
            data = multicam.sync(project, root, **opts)
        elif kind == "track":
            data = tracking.track_region(project, root, sequence, **opts)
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
                project, root, asset, analysis_kind, cache=cache, **options
            )
        elif kind == "components":
            data = {
                "components": components.list_components(
                    root,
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
            base = local(directory)
            if not base.is_dir():
                raise NotADirectoryError(f"Scene directory does not exist: {directory}")
            registry = scene_schema.SceneRegistry([base])
            if action == "folders":
                data = {"folders": registry.folders()}
            elif action == "list":
                data = {
                    "directory": base.relative_to(root).as_posix(),
                    "scenes": [item.model_dump(mode="json") for item in registry.scan()],
                    "folders": registry.folders(),
                }
            elif action in ("show", "inspect", "metadata", "controls"):
                spec = opts.get("scene")
                if not isinstance(spec, str) or not spec:
                    raise ValueError("Scene selection requires a scene path or id")
                scene_obj, scene_file = scene_target(spec, base)
                props = opts.get("props")
                if props is not None and not isinstance(props, dict):
                    raise ValueError("Scene props must be a JSON object")
                resolved = scene_schema.resolve_props(scene_obj, props)
                effective = scene_schema.effective_metadata(scene_obj, resolved).model_dump(
                    mode="json"
                )
                relative = scene_file.relative_to(root).as_posix()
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
                project_dir = local(directory)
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
                    "project": project_dir.relative_to(root).as_posix(),
                    "trusted": scene_remotion.is_trusted(project_dir, entry=entry),
                }
            else:
                raise ValueError("Remotion query action must be inventory, report or inspect")
        elif kind == "score":
            score, performance, source_meta = load_score_source(opts)
            action = opts.get("action", "summary")
            fps = rational_option(opts, "fps") or Fraction(30)
            sample_rate = score_int_option(opts, "sample_rate", minimum=1) or 48000
            if action == "summary":
                data = {
                    "source": source_meta,
                    "score": {
                        "format": score.format,
                        "id": score.id,
                        "title": score.title,
                        "composer": score.composer,
                        "key": score.key.model_dump(mode="json"),
                        "meter": score.meter.model_dump(mode="json"),
                        "tempo": score.tempo.model_dump(mode="json"),
                        "length": str(score.length),
                        "bars": score.total_bars(),
                        "voices": [
                            {
                                "id": voice.id,
                                "name": voice.name,
                                "instrument": voice.instrument,
                                "clef": voice.clef,
                                "staff": voice.staff,
                                "notes": len(voice.notes),
                            }
                            for voice in score.voices
                        ],
                        "chords": len(score.chords),
                        "dynamics": len(score.dynamics),
                        "sections": len(score.sections),
                        "motifs": len(score.motifs),
                        "repeats": len(score.repeats),
                    },
                    "clock": score.clock_summary(fps=fps, sample_rate=sample_rate),
                    "performance": scoring_performance.performance_summary(
                        score, performance
                    ),
                }
            elif action == "show":
                data = {
                    "source": source_meta,
                    "score": score.model_dump(mode="json"),
                    "performance": performance.model_dump(mode="json"),
                }
            elif action == "voices":
                data = {
                    "source": source_meta,
                    "voices": [
                        {
                            "id": voice.id,
                            "name": voice.name,
                            "instrument": voice.instrument,
                            "staff": voice.staff,
                            "clef": voice.clef,
                            "percussion": voice.percussion,
                            "drum_kit": voice.drum_kit,
                            "transposition": voice.transposition.model_dump(mode="json"),
                            "notes": len(voice.notes),
                        }
                        for voice in score.voices
                    ],
                }
            elif action == "voice":
                voice_id = opts.get("voice")
                if not isinstance(voice_id, str) or not voice_id:
                    raise ValueError("Score voice query requires options.voice")
                voice = score.voice(voice_id)
                data = {
                    "source": source_meta,
                    "voice": voice.model_dump(mode="json"),
                    "note_count": len(voice.notes),
                }
            elif action == "notes":
                voices_option = opts.get("voice", opts.get("voices"))
                if voices_option is None:
                    voice_filter = None
                elif isinstance(voices_option, str) and voices_option:
                    voice_filter = (voices_option,)
                elif isinstance(voices_option, list) and all(
                    isinstance(item, str) and item for item in voices_option
                ):
                    voice_filter = tuple(voices_option)
                else:
                    raise ValueError(
                        "Score notes filter voice must be a string or list of strings"
                    )
                if voice_filter is not None:
                    for voice_id in voice_filter:
                        score.voice(voice_id)
                note_id = opts.get("note")
                bar = score_int_option(opts, "bar", minimum=0)
                start = rational_option(opts, "start")
                end = rational_option(opts, "end")
                if start is not None and start < 0:
                    raise ValueError("Score note selection start cannot be negative")
                if end is not None and end < 0:
                    raise ValueError("Score note selection end cannot be negative")
                if start is not None and end is not None and end <= start:
                    raise ValueError("Score note selection end must be greater than start")
                if note_id is not None:
                    if not isinstance(note_id, str) or not note_id:
                        raise ValueError("Score note selection id must be a nonempty string")
                    voice_obj, note_obj = score.note(note_id)
                    rows = (
                        []
                        if voice_filter is not None and voice_obj.id not in voice_filter
                        else [(voice_obj, note_obj)]
                    )
                elif bar is not None:
                    rows = score.bar_notes(bar, voice_filter)
                else:
                    selected = set(voice_filter) if voice_filter is not None else None
                    rows = [
                        (voice_obj, note_obj)
                        for voice_obj in score.voices
                        if selected is None or voice_obj.id in selected
                        for note_obj in voice_obj.notes
                    ]
                if start is not None or end is not None:
                    rows = [
                        (voice_obj, note_obj)
                        for voice_obj, note_obj in rows
                        if (start is None or note_obj.end > start)
                        and (end is None or note_obj.onset < end)
                    ]
                rows.sort(
                    key=lambda pair: (pair[1].onset, pair[0].id, pair[1].id)
                )
                data = {
                    "source": source_meta,
                    "count": len(rows),
                    "notes": [
                        {
                            "voice": voice_obj.id,
                            "bar": score.bar_of(note_obj.onset),
                            **note_obj.model_dump(mode="json"),
                        }
                        for voice_obj, note_obj in rows
                    ],
                }
            elif action == "chords":
                chord_id = opts.get("chord")
                bar = score_int_option(opts, "bar", minimum=0)
                if chord_id is not None:
                    if not isinstance(chord_id, str) or not chord_id:
                        raise ValueError("Score chord selection id must be a nonempty string")
                    chords = [score.chord(chord_id)]
                else:
                    chords = sorted(score.chords, key=lambda item: (item.at, item.id))
                    if bar is not None:
                        span_start, span_end = score.meter.bar_span(bar)
                        chords = [
                            chord
                            for chord in chords
                            if chord.at < span_end and chord.end > span_start
                        ]
                data = {
                    "source": source_meta,
                    "count": len(chords),
                    "chords": [
                        {**chord.model_dump(mode="json"), "symbol": chord.symbol}
                        for chord in chords
                    ],
                }
            elif action == "sections":
                data = {
                    "source": source_meta,
                    "sections": [
                        section.model_dump(mode="json") for section in score.sections
                    ],
                }
            elif action == "clock":
                clock = scoring_clock.MusicalClock(
                    meter=score.meter,
                    tempo=score.tempo,
                    fps=fps,
                    sample_rate=sample_rate,
                )
                data = {
                    "source": source_meta,
                    "fps": str(clock.fps),
                    "sample_rate": clock.sample_rate,
                    "rounding": clock.rounding(),
                }
                bar = score_int_option(opts, "bar", minimum=0)
                position = rational_option(opts, "position")
                seconds = rational_option(opts, "seconds")
                frame = score_int_option(opts, "frame", minimum=0)
                sample = score_int_option(opts, "sample", minimum=0)
                if bar is not None:
                    point = clock.bar_time_point(bar)
                    data["query"] = {
                        "bar": bar,
                        "start_frame": clock.bar_start_frame(bar),
                        "start_sample": clock.bar_start_sample(bar),
                        "start_seconds": str(clock.bar_start_seconds(bar)),
                        "point": point.model_dump(mode="json"),
                    }
                elif position is not None:
                    data["query"] = {
                        "position": str(position),
                        "bar": clock.meter.bar_for_position(position),
                        "point": clock.position_time_point(position).model_dump(
                            mode="json"
                        ),
                    }
                elif seconds is not None:
                    resolved = clock.position_at_seconds(seconds)
                    point = clock.position_time_point(resolved)
                    data["query"] = {
                        "seconds": str(seconds),
                        "position": str(resolved),
                        "bar": clock.meter.bar_for_position(resolved),
                        "frame": point.frame,
                        "sample": point.sample,
                    }
                elif frame is not None:
                    resolved_seconds = clock.frame_to_seconds(frame)
                    resolved_position = clock.position_at_seconds(resolved_seconds)
                    data["query"] = {
                        "frame": frame,
                        "seconds": str(resolved_seconds),
                        "sample": clock.seconds_to_sample(resolved_seconds),
                        "position": str(resolved_position),
                        "bar": clock.meter.bar_for_position(resolved_position),
                    }
                elif sample is not None:
                    resolved_seconds = clock.sample_to_seconds(sample)
                    resolved_position = clock.position_at_seconds(resolved_seconds)
                    data["query"] = {
                        "sample": sample,
                        "seconds": str(resolved_seconds),
                        "frame": clock.seconds_to_frame(resolved_seconds),
                        "position": str(resolved_position),
                        "bar": clock.meter.bar_for_position(resolved_position),
                    }
                else:
                    data["summary"] = score.clock_summary(
                        fps=fps, sample_rate=sample_rate
                    )
                    data["bars"] = [
                        clock.bar_time_point(bar.number).model_dump(mode="json")
                        for bar in score.meter.bars_until(score.length)
                    ]
            elif action == "performance":
                data = {
                    "source": source_meta,
                    "summary": scoring_performance.performance_summary(
                        score, performance
                    ),
                    "performance": performance.model_dump(mode="json"),
                }
            elif action in ("edit_view", "edit-view"):
                from .scoring.edit_to_picture import build_edit_view

                bars = opts.get("bars")
                voices = opts.get("voices")
                if bars is not None:
                    if not isinstance(bars, list) or any(
                        isinstance(item, bool) or not isinstance(item, int)
                        for item in bars
                    ):
                        raise ValueError("Score edit_view bars must be a list of integers")
                if voices is not None:
                    if not isinstance(voices, list) or any(
                        not isinstance(item, str) or not item for item in voices
                    ):
                        raise ValueError("Score edit_view voices must be a list of strings")
                view = build_edit_view(
                    score,
                    performance,
                    bars=bars,
                    voices=voices,
                    fps=fps,
                    sample_rate=sample_rate,
                )
                data = {"source": source_meta, "view": view.model_dump(mode="json")}
            elif action in ("render_plan", "render-plan"):
                plan = score_plan_from_options(score, performance, opts)
                include_plan = opts.get("include_plan", False)
                if not isinstance(include_plan, bool):
                    raise ValueError("Scoring option include_plan must be a boolean")
                data = {
                    "source": source_meta,
                    "summary": score_plan_summary(plan),
                }
                if include_plan:
                    data["plan"] = plan.model_dump(mode="json")
            else:
                raise ValueError(
                    "Score query action must be summary, show, voices, voice, notes, "
                    "chords, sections, clock, performance, edit_view or render_plan"
                )
        elif kind == "instruments":
            action = opts.get("action", "index")
            instrument_index = instruments_index()
            if action in ("auditions", "audition-inventory"):
                from .scoring.audition_inventory import classify_auditions

                requested = opts.get("requested")
                if requested is not None and (
                    not isinstance(requested, list)
                    or any(
                        not isinstance(item, str) or not item
                        for item in requested
                    )
                ):
                    raise ValueError(
                        "Audition inventory requested must be a list of instrument IDs"
                    )
                inventory = classify_auditions(
                    requested=requested, index=instrument_index
                )
                return inventory.model_dump(mode="json")
            if action != "index":
                raise ValueError(
                    "Instrument query action must be index or auditions"
                )
            instrument_id = opts.get("instrument")
            if instrument_id is not None:
                if not isinstance(instrument_id, str) or not instrument_id:
                    raise ValueError("Instrument id must be a nonempty string")
                entry = instrument_index.entry(instrument_id)
                data = {
                    "summary": instrument_index.summary(),
                    "instrument": entry.model_dump(mode="json"),
                    "permissions": entry.permissions_metadata(),
                    "preview": instrument_index.preview_for(instrument_id),
                    "instruction_map": list(
                        scoring_instruments.instruction_map(entry)
                    ),
                }
            else:
                family = opts.get("family")
                engine = opts.get("engine")
                if family is not None and not isinstance(family, str):
                    raise ValueError("Instrument family filter must be a string")
                if engine is not None and not isinstance(engine, str):
                    raise ValueError("Instrument engine filter must be a string")
                coverage = opts.get("coverage", False)
                if not isinstance(coverage, bool):
                    raise ValueError("Instrument coverage option must be a boolean")
                rows = instrument_index.entries
                if family is not None:
                    rows = tuple(row for row in rows if row.family == family)
                if engine is not None:
                    rows = tuple(row for row in rows if row.engine == engine)
                data = {
                    "summary": instrument_index.summary(),
                    "count": len(rows),
                    "filters": {"family": family, "engine": engine},
                    "instruments": [
                        {
                            "id": row.id,
                            "name": row.name,
                            "family": row.family,
                            "engine": row.engine,
                            "program": row.program,
                            "drum_kit": row.drum_kit,
                            "articulations": [item.name for item in row.articulations],
                            "dependencies": list(row.dependencies),
                        }
                        for row in rows
                    ],
                }
                if coverage:
                    data["coverage"] = scoring_instruments.gm_coverage(
                        instrument_index
                    )
        elif kind == "search":
            from .search import build_index, query_search

            action = opts.get("action", "query")
            if action == "index":
                data = build_index(
                    project,
                    root,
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
                    image = local(image).relative_to(root).as_posix()
                data = query_search(
                    project,
                    root,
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

    @app.tool()
    def edit(
        operations: list[dict] | None = None,
        expected_revision: int | None = None,
        action: Literal[
            "apply",
            "undo",
            "redo",
            "branch",
            "promote",
            "discard",
            "update",
            "reapply",
            "reset",
            "detach",
            "delete",
            "component",
            "scene_patch",
            "score_patch",
            "repair",
            "typography",
        ] = "apply",
        branch: str | None = None,
        component: str | None = None,
        component_action: Literal[
            "apply", "update", "reapply", "reset", "detach", "delete"
        ] | None = None,
        instance: str | None = None,
        preset: str | None = None,
        selection: dict | None = None,
        params: dict | None = None,
        tokens: dict | None = None,
        inputs: dict | None = None,
        reset: list[str] | None = None,
        speech_seconds: list | None = None,
        dry_run: bool = False,
        scene: str | None = None,
        patches: dict | None = None,
        score: str | None = None,
        target: Literal["score", "performance"] = "score",
        request: dict | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Apply a batch as one revision, undo/redo, manage a branch, build/apply/update/reapply/reset/detach/delete a component instance atomically, patch project-local scene JSON properties with action='scene_patch' (scene and patches), or patch score/performance JSON properties with action='score_patch' (score, patches, target), or run editorial repair/typography requests with action='repair' (request dict, or instance to remove; dry_run/expected/reset/force) or action='typography' (request dict with dry_run/expected/reset), with optional dry_run and expected revision."""
        if action in ("repair", "typography"):
            if operations or branch is not None:
                raise ValueError("Editorial edits cannot include project operations or branches")
            if any(
                value is not None
                for value in (
                    component,
                    component_action,
                    preset,
                    selection,
                    params,
                    tokens,
                    inputs,
                    speech_seconds,
                    scene,
                    patches,
                    score,
                )
            ):
                raise ValueError("Editorial edits cannot include component, scene or score fields")
            if action == "repair":
                from .repair import apply_repair, remove_repair

                if request is not None and instance is not None:
                    raise ValueError("Repair edit accepts either request or instance, not both")
                if request is not None:
                    if not isinstance(request, dict):
                        raise ValueError("Repair request must be a JSON object")
                    result = apply_repair(
                        store,
                        request,
                        expected=expected_revision,
                        dry_run=dry_run,
                        reset=reset,
                    )
                elif instance:
                    if preset is not None:
                        raise ValueError("Repair removal does not accept preset")
                    result = remove_repair(
                        store,
                        instance,
                        expected=expected_revision,
                        force=force,
                    )
                else:
                    raise ValueError("Repair edit requires a request object or instance")
                if not dry_run:
                    scoped(store.load())
                return result
            from .typography import apply_typography

            if not isinstance(request, dict):
                raise ValueError("Typography edit requires a request object")
            if instance is not None:
                raise ValueError("Typography edit selects its target inside request")
            result = apply_typography(
                store,
                request,
                expected=expected_revision,
                dry_run=dry_run,
                reset=reset,
            )
            if not dry_run:
                scoped(store.load())
            return result
        if action == "scene_patch":
            if operations or branch is not None:
                raise ValueError("Scene patches cannot include project operations or branches")
            if any(
                value is not None
                for value in (
                    component,
                    instance,
                    preset,
                    selection,
                    params,
                    tokens,
                    inputs,
                    reset,
                    speech_seconds,
                )
            ) or component_action is not None:
                raise ValueError("Scene patches cannot include component edit fields")
            if not isinstance(scene, str) or not scene:
                raise ValueError("Scene patch requires a scene path")
            if not isinstance(patches, dict) or not patches:
                raise ValueError("Scene patch requires a non-empty patches object")
            target = local(scene)
            if not target.is_file():
                raise FileNotFoundError(f"Scene not found: {scene}")
            with FileLock(str(target) + ".lock", timeout=10):
                loaded = scene_schema.load_scene(target)
                patched = scene_patch.patch_scene_many(loaded, patches)
                if expected_revision is not None:
                    current = store.load()
                    if current.revision != expected_revision:
                        from .store import ConflictError

                        raise ConflictError(
                            f"Expected revision {expected_revision}, found {current.revision}"
                        )
                changed = patched != loaded
                if changed and not dry_run:
                    scene_schema.dump_scene(patched, target)
            result: dict[str, Any] = {
                "scene": target.relative_to(root).as_posix(),
                "paths": list(patches),
                "changed": changed,
                "revision": store.load().revision,
            }
            if dry_run:
                result["dry_run"] = True
            return result
        if action == "score_patch":
            if operations or branch is not None:
                raise ValueError("Score patches cannot include project operations or branches")
            if any(
                value is not None
                for value in (
                    component,
                    instance,
                    preset,
                    selection,
                    params,
                    tokens,
                    inputs,
                    reset,
                    speech_seconds,
                    scene,
                )
            ) or component_action is not None:
                raise ValueError("Score patches cannot include scene or component edit fields")
            if not isinstance(score, str) or not score:
                raise ValueError("Score patch requires a score path")
            if not isinstance(patches, dict) or not patches:
                raise ValueError("Score patch requires a non-empty patches object")
            if target not in ("score", "performance"):
                raise ValueError("Score patch target must be score or performance")
            target_path = local(score)
            if not target_path.is_file():
                raise FileNotFoundError(f"Score document not found: {score}")
            model = (
                scoring_models.Score
                if target == "score"
                else scoring_models.Performance
            )
            with FileLock(str(target_path) + ".lock", timeout=10):
                source_text = target_path.read_text(encoding="utf8")
                try:
                    source_document = json.loads(
                        source_text, parse_constant=reject_json_constant
                    )
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid {target} JSON in {score}: {exc}"
                    ) from exc
                if not isinstance(source_document, dict):
                    raise ValueError(f"{target} document must be a JSON object")
                original = model.model_validate(source_document)
                document = copy.deepcopy(source_document)
                for path, value in patches.items():
                    if not isinstance(path, str) or not path:
                        raise ValueError("Score patch paths must be nonempty strings")
                    patch_json_document(document, path, value)
                try:
                    updated = model.model_validate(document)
                except Exception as exc:
                    raise ValueError(f"Patched {target} is invalid: {exc}") from exc
                if expected_revision is not None:
                    current = store.load()
                    if current.revision != expected_revision:
                        from .store import ConflictError

                        raise ConflictError(
                            f"Expected revision {expected_revision}, found {current.revision}"
                        )
                changed = updated != original
                if changed and not dry_run:
                    temporary = target_path.with_suffix(target_path.suffix + ".tmp")
                    temporary.write_text(
                        json.dumps(
                            updated.model_dump(mode="json"),
                            ensure_ascii=False,
                            sort_keys=True,
                            indent=2,
                        )
                        + "\n",
                        encoding="utf8",
                    )
                    temporary.replace(target_path)
            result = {
                "document": target_path.relative_to(root).as_posix(),
                "target": target,
                "paths": list(patches),
                "changed": changed,
                "revision": store.load().revision,
            }
            if dry_run:
                result["dry_run"] = True
            return result
        component_actions = {"update", "reapply", "reset", "detach", "delete"}
        is_component = (
            component is not None
            or instance is not None
            or component_action is not None
            or action in component_actions
            or action == "component"
        )
        if is_component:
            if branch is not None:
                raise ValueError(
                    "Component edits target the active project; do not pass a branch"
                )
            if operations:
                raise ValueError("Component edits cannot include batch operations")
            if action in ("undo", "redo", "branch", "promote", "discard"):
                raise ValueError(f"Action {action} cannot be combined with a component edit")
            chosen = component_action or (
                "apply" if action in ("apply", "component") else action
            )
            if chosen not in (
                "apply",
                "update",
                "reapply",
                "reset",
                "detach",
                "delete",
            ):
                raise ValueError(f"Unknown component action: {chosen}")
            payload: dict[str, Any] = {"op": "component", "action": chosen}
            if component is not None:
                payload["component"] = component
            if instance is not None:
                payload["instance"] = instance
            if preset is not None:
                payload["preset"] = preset
            if selection is not None:
                payload["selection"] = selection
            if params is not None:
                payload["params"] = params
            if tokens is not None:
                payload["tokens"] = tokens
            if inputs is not None:
                payload["inputs"] = inputs
            if reset is not None:
                payload["reset"] = reset
            if speech_seconds is not None:
                payload["speech_seconds"] = speech_seconds
            edit_obj = edit_ops.ComponentEdit.model_validate(payload)
            old = store.load()
            if expected_revision is not None and old.revision != expected_revision:
                from .store import ConflictError

                raise ConflictError(
                    f"Expected revision {expected_revision}, found {old.revision}"
                )
            if dry_run:
                planned = components.plan_component(old, root, edit_obj)
                scoped(planned.project)
                return {
                    "revision": old.revision,
                    "dry_run": True,
                    "changed": planned.project != old,
                    **planned.report,
                }
            planned = components.plan_component(old, root, edit_obj)
            scoped(planned.project)
            project, report = store.commit_component(
                edit_obj, expected=expected_revision
            )
            return report
        if action in ("undo", "redo"):
            if operations or branch is not None:
                raise ValueError("History actions cannot include edits or branches")
            project = (store.undo if action == "undo" else store.redo)(
                expected=expected_revision
            )
            return {"revision": project.revision}
        if action in ("branch", "promote", "discard"):
            if not branch:
                raise ValueError(f"Action {action} requires a branch name")
            if action == "discard":
                if operations:
                    raise ValueError("Discard cannot include edits")
                return {
                    "branch": branch,
                    "revision": store.branch_delete(branch),
                }
            if action == "promote":
                if operations:
                    raise ValueError("Promote cannot include edits")
                project = store.promote(
                    branch, expected=expected_revision, remove=False
                )
                return {"branch": branch, "revision": project.revision}
            ops = edit_ops.Batch.validate_python(operations or [])
            old = store.branch(branch) if branch in store.branches() else store.load()
            for op in ops:
                if isinstance(op, (edit_ops.Register, edit_ops.UpdateAsset)):
                    if op.asset.path:
                        local(op.asset.path)
                    if op.asset.proxy:
                        local(op.asset.proxy)
            scoped(edit_ops.apply(old, *ops, root=root))
            if branch not in store.branches():
                store.create_branch(branch, expected=expected_revision)
            project = store.branch_commit(branch, *ops, expected=expected_revision)
            return {"branch": branch, "revision": project.revision}
        if branch is not None:
            raise ValueError("Use action='branch' to edit a branch")
        old = store.load()
        ops = edit_ops.Batch.validate_python(operations)
        for op in ops:
            if isinstance(op, (edit_ops.Register, edit_ops.UpdateAsset)):
                if op.asset.path:
                    local(op.asset.path)
                if op.asset.proxy:
                    local(op.asset.proxy)
        candidate = edit_ops.apply(old, *ops, root=root)
        scoped(candidate)
        project = store.commit(
            *ops, expected=old.revision if expected_revision is None else expected_revision
        )
        return {"revision": project.revision}

    @app.tool()
    def inspect(
        kind: View = "plan",
        output: str | None = None,
        sequence: str = "main",
        window: FrameRange | None = None,
        solo: str | None = None,
        overwrite: bool = False,
        diagnostic: Literal["scene", "remotion", "score", "editorial"] | None = None,
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Resolve source reads, generate an optional PNG, WAV or loudness report, or run optional scene, Remotion, score or editorial diagnostics without modifying projects or executing Remotion project code."""
        if diagnostic is not None:
            opts = options or {}
            if not isinstance(opts, dict):
                raise ValueError("Diagnostic options must be an object")
            if diagnostic == "scene":
                spec = opts.get("scene")
                if not isinstance(spec, str) or not spec:
                    raise ValueError("Scene diagnostic requires options.scene path or id")
                directory = opts.get("directory", ".")
                if not isinstance(directory, str):
                    raise ValueError("Scene directory must be a project-relative path")
                base = local(directory)
                if not base.is_dir():
                    raise NotADirectoryError(f"Scene directory does not exist: {directory}")
                scene_obj, scene_file = scene_target(spec, base)
                props = opts.get("props")
                if props is not None and not isinstance(props, dict):
                    raise ValueError("Scene props must be a JSON object")
                resolved = scene_schema.resolve_props(scene_obj, props)
                effective = scene_schema.effective_metadata(scene_obj, resolved).model_dump(
                    mode="json"
                )
                report: dict[str, Any] = {
                    "valid": True,
                    "id": scene_obj.id,
                    "schema_version": scene_obj.schema_version,
                    "scene": scene_file.relative_to(root).as_posix(),
                    "layers": len(list(scene_schema.iter_layers(scene_obj.layers))),
                    "resolved_props": resolved,
                    "effective_metadata": effective,
                    "metadata": scene_patch.scene_metadata_report(scene_obj),
                }
                frame = opts.get("frame")
                if frame is not None:
                    if isinstance(frame, bool) or not isinstance(frame, (int, float)):
                        raise ValueError("Scene diagnostic frame must be a number")
                    with scene_evaluate.SceneEvaluator(scene_obj, props=resolved, root=root) as evaluator:
                        evaluator.validate_assets()
                        array = evaluator.frame(frame)
                        report["frame"] = {
                            "frame": frame,
                            "shape": list(array.shape),
                            "mean": round(float(array.mean()), 6),
                            "alpha_mean": round(float(array[..., 3].mean()), 6)
                            if array.ndim == 3 and array.shape[2] == 4
                            else None,
                            "warnings": list(evaluator.warnings),
                        }
                return report
            if diagnostic == "score":
                score, performance, source_meta = load_score_source(opts)
                plan = score_plan_from_options(score, performance, opts)
                fps = rational_option(opts, "fps") or Fraction(30)
                sample_rate = score_int_option(opts, "sample_rate", minimum=1) or 48000
                return {
                    "valid": True,
                    "source": source_meta,
                    "score_id": score.id,
                    "clock": score.clock_summary(fps=fps, sample_rate=sample_rate),
                    "plan": score_plan_summary(plan),
                    "diagnostics": [
                        item.model_dump(mode="json") for item in plan.diagnostics
                    ],
                }
            if diagnostic == "editorial":
                from . import moments as editorial_moments
                from . import repair as editorial_repair
                from . import typography as editorial_typography
                from .compare import resolve_variant

                action = opts.get("action")
                seq_name = opts.get("sequence", sequence)
                if not isinstance(seq_name, str) or not seq_name:
                    raise ValueError("Editorial diagnostic sequence must be a string")

                def output_path(key: str) -> Path:
                    raw = opts.get(key)
                    if raw is None and key == "output":
                        raw = output
                    if not isinstance(raw, str) or not raw:
                        raise ValueError(
                            f"Editorial diagnostic requires options.{key} path"
                        )
                    return local(raw)

                def optional_window(key: str):
                    raw = opts.get(key)
                    if raw is None and key == "window":
                        raw = window
                    if raw is None:
                        return None
                    if isinstance(raw, FrameRange):
                        return raw
                    if isinstance(raw, dict):
                        return FrameRange.model_validate(raw)
                    if (
                        isinstance(raw, (list, tuple))
                        and len(raw) == 2
                        and all(
                            isinstance(item, int) and not isinstance(item, bool)
                            for item in raw
                        )
                    ):
                        return FrameRange(start=raw[0], end=raw[1])
                    raise ValueError(
                        f"Editorial diagnostic {key} must be two frames or a window object"
                    )

                project = store.load()
                if action == "contact_sheet":
                    frames = opts.get("frames")
                    if frames is not None and (
                        not isinstance(frames, list)
                        or any(
                            isinstance(item, bool) or not isinstance(item, int)
                            for item in frames
                        )
                    ):
                        raise ValueError("Contact sheet frames must be a list of integers")
                    columns = opts.get("columns", 4)
                    tile_width = opts.get("tile_width", 320)
                    labels = opts.get("labels", True)
                    if any(
                        isinstance(value, bool) or not isinstance(value, int)
                        for value in (columns, tile_width)
                    ) or not isinstance(labels, bool):
                        raise ValueError(
                            "Contact sheet columns/tile_width must be integers and labels boolean"
                        )
                    return editorial_moments.contact_sheet(
                        project,
                        root,
                        output_path("output"),
                        sequence=seq_name,
                        window=optional_window("window"),
                        frames=frames,
                        columns=columns,
                        tile_width=tile_width,
                        labels=labels,
                        overwrite=opts.get("overwrite", overwrite),
                    )
                if action == "audio_excerpt":
                    return editorial_moments.audio_excerpt(
                        project,
                        root,
                        output_path("output"),
                        sequence=seq_name,
                        window=optional_window("window"),
                        solo=opts.get("solo", solo),
                        overwrite=opts.get("overwrite", overwrite),
                    )
                if action == "before_after_loop":
                    before_raw = opts.get("before", "current")
                    if not isinstance(before_raw, str):
                        raise ValueError("before_after_loop before must be a variant string")
                    before_project, _ = resolve_variant(store, before_raw)
                    max_frames = opts.get("max_frames", 12)
                    tile_width = opts.get("tile_width", 320)
                    animation = opts.get("animation", True)
                    if any(
                        isinstance(value, bool) or not isinstance(value, int)
                        for value in (max_frames, tile_width)
                    ) or not isinstance(animation, bool):
                        raise ValueError(
                            "before_after_loop max_frames/tile_width must be integers and animation boolean"
                        )
                    return editorial_repair.before_after_loop(
                        before_project,
                        store,
                        root,
                        output_path("output"),
                        sequence=seq_name,
                        span=optional_window("span")
                        or optional_window("window")
                        or window,
                        instance=opts.get("instance"),
                        max_frames=max_frames,
                        tile_width=tile_width,
                        animation=animation,
                        overwrite=opts.get("overwrite", overwrite),
                    )
                if action == "typography_preview":
                    target = opts.get("target")
                    if not isinstance(target, (str, dict)):
                        raise ValueError(
                            "typography_preview requires options.target string or object"
                        )
                    raw_dir = opts.get("output_dir", opts.get("output"))
                    if raw_dir is None:
                        raw_dir = output
                    if not isinstance(raw_dir, str) or not raw_dir:
                        raise ValueError(
                            "typography_preview requires options.output_dir"
                        )
                    output_dir = local(raw_dir)
                    fallbacks = opts.get("fallback_fonts", [])
                    if not isinstance(fallbacks, list) or any(
                        not isinstance(item, str) or not item for item in fallbacks
                    ):
                        raise ValueError(
                            "typography_preview fallback_fonts must be a list of paths"
                        )
                    scale = opts.get("scale", 1.0)
                    if isinstance(scale, bool) or not isinstance(scale, (int, float)):
                        raise ValueError("typography_preview scale must be a number")
                    style = opts.get("style")
                    if style is not None and not isinstance(style, dict):
                        raise ValueError("typography_preview style must be an object")
                    return editorial_typography.preview_typography(
                        project,
                        root,
                        target,
                        sequence=seq_name,
                        aspects=opts.get("aspects"),
                        output_dir=output_dir,
                        background=opts.get("background", "#101820"),
                        overwrite=opts.get("overwrite", overwrite),
                        style=style,
                        text=opts.get("text"),
                        scale=scale,
                        fallback_fonts=tuple(fallbacks),
                    )
                raise ValueError(
                    "Editorial diagnostic action must be contact_sheet, audio_excerpt, "
                    "before_after_loop or typography_preview"
                )
            directory = opts.get("directory", ".")
            entry = opts.get("entry", "index.tsx")
            if not isinstance(directory, str) or not isinstance(entry, str):
                raise ValueError("Remotion directory and entry must be strings")
            project_dir = local(directory)
            if not project_dir.is_dir():
                raise NotADirectoryError(
                    f"Remotion project directory does not exist: {directory}"
                )
            info = scene_remotion.runtime_diagnostics(project_dir, entry=entry)
            info["project"] = project_dir.relative_to(root).as_posix()
            info["trusted"] = scene_remotion.is_trusted(project_dir, entry=entry)
            info["project_execution"] = "none"
            return info
        from .inspection import inspect as review

        return review(
            store.load(),
            root,
            kind,
            local(output) if output else None,
            sequence,
            window,
            solo,
            overwrite=overwrite,
        )

    @app.tool()
    def render(
        output: str,
        sequence: str = "main",
        window: FrameRange | None = None,
        preview: bool = False,
        overwrite: bool = False,
        kind: Literal["sequence", "scene", "remotion", "score", "sfx"] = "sequence",
        source: str | None = None,
        options: dict | None = None,
        segment_cache: bool = False,
    ) -> dict[str, Any]:
        """Queue an MP4 from the current immutable revision, a native scene preview/bounce, a trusted Remotion composition render, a score bounce or an SFX WAV. For score pass options.style, style_bars, bpm and seed. For sfx pass options.effect, seconds and seed. Poll jobs for completion."""
        opts = options or {}
        if not isinstance(opts, dict):
            raise ValueError("Render options must be an object")
        destination = local(output)
        job = uuid4().hex
        stop = Event()
        progress = {"phase": "queued", "rendered": 0, "total": None}

        def noticed(info):
            progress.update(info)

        project = store.load()
        revision = project.revision
        if kind == "sequence":
            if source is not None or opts:
                raise ValueError("Sequence renders do not accept source or options")

            def run():
                stats = {}
                result = media.render(
                    project,
                    sequence,
                    destination,
                    root=root,
                    window=window,
                    preview=preview,
                    stats=stats,
                    cancelled=stop,
                    overwrite=overwrite,
                    progress=noticed,
                    segment_cache=bool(segment_cache) and not preview,
                )
                return {
                    "output": str(destination),
                    "frames": result.window.length,
                    "cache": stats,
                }

        elif kind == "scene":
            if window is not None:
                raise ValueError("Scene renders use options.start/end rather than window")
            if not isinstance(source, str) or not source:
                raise ValueError("Scene render requires a source scene path or id")
            directory = opts.get("directory", ".")
            if not isinstance(directory, str):
                raise ValueError("Scene directory must be a project-relative path")
            base = local(directory)
            if not base.is_dir():
                raise NotADirectoryError(f"Scene directory does not exist: {directory}")
            scene_obj, _ = scene_target(source, base)
            props = opts.get("props")
            if props is not None and not isinstance(props, dict):
                raise ValueError("Scene render props must be a JSON object")
            resolved_props = scene_schema.resolve_props(scene_obj, props)
            fmt = opts.get("format", "video")
            if fmt not in ("still", "frames", "video", "overlay", "audio"):
                raise ValueError(
                    "Scene render format must be still, frames, video, overlay or audio"
                )
            allowed = {
                "still": {"frame", "width", "height", "transparent"},
                "frames": {"start", "end", "pattern", "width", "height", "transparent"},
                "video": {"mux_audio"},
                "overlay": {"start", "end", "codec", "with_audio", "opaque", "width", "height"},
                "audio": {"codec"},
            }[fmt] | {"props", "format", "directory"}
            unknown = sorted(set(opts) - allowed)
            if unknown:
                raise ValueError(f"Unknown scene render option: {unknown[0]}")

            def integer(key, default=None, minimum=0):
                value = opts.get(key, default)
                if value is None:
                    return None
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"Scene render option {key} must be an integer")
                if value < minimum:
                    raise ValueError(
                        f"Scene render option {key} must be at least {minimum}"
                    )
                return value

            def boolean(key, default=False):
                value = opts.get(key, default)
                if not isinstance(value, bool):
                    raise ValueError(f"Scene render option {key} must be a boolean")
                return value

            def text(key, default=None):
                value = opts.get(key, default)
                if value is None:
                    return None
                if not isinstance(value, str) or not value:
                    raise ValueError(f"Scene render option {key} must be a nonempty string")
                return value

            width = integer("width", minimum=1)
            height = integer("height", minimum=1)
            start = integer("start", 0)
            end = integer("end")
            transparent = boolean("transparent", False)
            frame = integer("frame", 0)
            pattern = text("pattern")
            codec = text("codec")
            mux_audio = boolean("mux_audio", True)
            with_audio = boolean("with_audio", False)
            opaque = boolean("opaque", False)
            if fmt in ("frames", "overlay") and end is not None and end <= start:
                raise ValueError("Frame range [start, end) must be nonempty")

            def run():
                if fmt == "still":
                    result = scene_render.render_still(
                        scene_obj,
                        destination,
                        props=resolved_props,
                        frame=frame,
                        root=root,
                        width=width,
                        height=height,
                        transparent=transparent,
                        overwrite=overwrite,
                        cancelled=stop,
                        progress=noticed,
                    )
                elif fmt == "frames":
                    result = scene_render.render_frames(
                        scene_obj,
                        destination,
                        props=resolved_props,
                        start=start,
                        end=end,
                        pattern=pattern or scene_render.DEFAULT_FRAME_PATTERN,
                        root=root,
                        width=width,
                        height=height,
                        transparent=transparent,
                        overwrite=overwrite,
                        cancelled=stop,
                        progress=noticed,
                    )
                elif fmt == "audio":
                    result = scene_render.render_audio(
                        scene_obj,
                        destination,
                        props=resolved_props,
                        root=root,
                        codec=codec or "pcm_s16le",
                        overwrite=overwrite,
                        cancelled=stop,
                        progress=noticed,
                    )
                elif fmt == "overlay":
                    result = scene_render.render_overlay(
                        scene_obj,
                        destination,
                        props=resolved_props,
                        start=start,
                        end=end,
                        root=root,
                        width=width,
                        height=height,
                        transparent=not opaque,
                        codec=codec or "prores4444",
                        with_audio=with_audio,
                        overwrite=overwrite,
                        cancelled=stop,
                        progress=noticed,
                    )
                else:
                    result = scene_render.render_video(
                        scene_obj,
                        destination,
                        props=resolved_props,
                        root=root,
                        mux_audio=mux_audio,
                        preview=preview,
                        overwrite=overwrite,
                        cancelled=stop,
                        progress=noticed,
                    )
                return scene_render_payload(result)

        elif kind == "remotion":
            if window is not None:
                raise ValueError("Remotion renders use options.frame_range rather than window")
            if not isinstance(source, str) or not source:
                raise ValueError("Remotion render requires a source project directory")
            unknown = sorted(
                set(opts)
                - {
                    "composition",
                    "entry",
                    "props",
                    "codec",
                    "pixel_format",
                    "opaque",
                    "muted",
                    "frame_range",
                    "timeout",
                }
            )
            if unknown:
                raise ValueError(f"Unknown Remotion render option: {unknown[0]}")
            project_dir = local(source)
            if not project_dir.is_dir():
                raise NotADirectoryError(f"Remotion project directory does not exist: {source}")
            composition = opts.get("composition")
            if not isinstance(composition, str) or not composition:
                raise ValueError("Remotion render requires options.composition")
            entry = opts.get("entry", "index.tsx")
            if not isinstance(entry, str) or not entry:
                raise ValueError("Remotion entry must be a nonempty string")
            props = opts.get("props") or {}
            if not isinstance(props, dict):
                raise ValueError("Remotion render props must be a JSON object")
            codec = opts.get("codec", "prores4444")
            pixel_format = opts.get("pixel_format", "yuva444p10le")
            if not isinstance(codec, str) or not codec:
                raise ValueError("Remotion codec must be a nonempty string")
            if not isinstance(pixel_format, str) or not pixel_format:
                raise ValueError("Remotion pixel_format must be a nonempty string")
            opaque = opts.get("opaque", False)
            muted = opts.get("muted", False)
            if not isinstance(opaque, bool) or not isinstance(muted, bool):
                raise ValueError("Remotion opaque and muted options must be booleans")
            frame_range = opts.get("frame_range")
            if frame_range is not None:
                if (
                    not isinstance(frame_range, (list, tuple))
                    or len(frame_range) != 2
                    or any(
                        isinstance(value, bool) or not isinstance(value, int)
                        for value in frame_range
                    )
                ):
                    raise ValueError("Remotion frame_range must be two integers")
                if frame_range[0] < 0 or frame_range[1] <= frame_range[0]:
                    raise ValueError("Remotion frame_range must be a nonempty [start, end)")
                frame_range = (frame_range[0], frame_range[1])
            timeout = opts.get("timeout", 600.0)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("Remotion timeout must be a number")
            timeout = float(timeout)
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("Remotion timeout must be positive and finite")
            if not destination.parent.is_dir():
                raise ValueError(f"Output directory does not exist: {destination.parent}")
            if destination.exists() and not overwrite:
                raise FileExistsError(destination)
            if not scene_remotion.is_trusted(project_dir, entry=entry):
                raise ValueError(
                    "Remotion project is not trusted; trust it explicitly with the CLI first"
                )

            def run():
                return scene_remotion.render_composition(
                    project_dir,
                    composition,
                    destination,
                    entry=entry,
                    props=props,
                    timeout=timeout,
                    cancelled=stop.is_set,
                    codec=codec,
                    pixel_format=pixel_format,
                    transparent=not opaque,
                    muted=muted,
                    frame_range=frame_range,
                    overwrite=overwrite,
                )

        elif kind == "sfx":
            if source is not None or window is not None or set(opts) - {"effect", "seconds", "seed"}:
                raise ValueError("SFX takes only effect, seconds and seed in options")
            if not isinstance(opts.get("effect"), str) or opts["effect"] not in scoring_studio.EFFECTS:
                raise ValueError("Choose an effect from discover().scoring.palette.effects")
            if not destination.parent.is_dir() or destination.suffix.lower() != ".wav":
                raise ValueError("Choose a local WAV file in an existing directory")
            if destination.exists() and not overwrite:
                raise FileExistsError(destination)

            def run():
                if stop.is_set():
                    raise InterruptedError("Render cancelled")
                progress.update(phase="rendering")
                report = scoring_studio.write_effect(output=destination, overwrite=overwrite, **opts)
                progress.update(phase="finished", rendered=report["samples"], total=report["samples"])
                return {"kind": "sfx", **report}

        elif kind == "score":
            if window is not None:
                raise ValueError("Score renders use options start/end rather than window")
            unknown = sorted(
                set(opts)
                - {
                    "score",
                    "exercise",
                    "style",
                    "style_bars",
                    "bpm",
                    "performance",
                    "seed",
                    "fps",
                    "sample_rate",
                    "resolution",
                    "plan_id",
                    "start_sample",
                    "end_sample",
                    "start_position",
                    "end_position",
                    "preroll_samples",
                    "worker_buffer",
                    "include_worker",
                    "delivery",
                    "format",
                    "base_name",
                }
            )
            if unknown:
                raise ValueError(f"Unknown score render option: {unknown[0]}")
            if "style" not in opts and ("style_bars" in opts or "bpm" in opts):
                raise ValueError("style_bars and bpm require a style")
            score_opts = dict(opts)
            if source is not None:
                if not isinstance(source, str) or not source:
                    raise ValueError(
                        "Score render source must be a project-relative score path"
                    )
                if score_opts.get("score") is not None:
                    raise ValueError(
                        "Specify the score file via source or options.score, not both"
                    )
                score_opts["score"] = source
            score, performance, source_meta = load_score_source(score_opts)
            seed = opts.get("seed", 0 if "style" in opts else 1)
            if isinstance(seed, bool) or not isinstance(seed, int):
                raise ValueError("Score render seed must be an integer")
            plan = score_plan_from_options(score, performance, opts)
            delivery = opts.get("delivery", False)
            if not isinstance(delivery, bool):
                raise ValueError("Score render delivery option must be a boolean")
            explicit_format = opts.get("format")
            if explicit_format is not None and explicit_format not in ("wav", "flac"):
                raise ValueError("Score render format must be wav or flac")
            if delivery:
                fmt = explicit_format or "wav"
                base_name = opts.get("base_name", "master")
                if (
                    not isinstance(base_name, str)
                    or not base_name
                    or "/" in base_name
                    or "\\" in base_name
                    or base_name in (".", "..")
                ):
                    raise ValueError("Score delivery base_name must be a safe filename")
                if not destination.parent.is_dir():
                    raise ValueError(
                        f"Output directory does not exist: {destination.parent}"
                    )
                if destination.exists():
                    if not destination.is_dir():
                        raise NotADirectoryError(
                            f"Score delivery output is not a directory: {destination}"
                        )
                    if not overwrite and any(destination.iterdir()):
                        raise FileExistsError(destination)
            else:
                suffix = destination.suffix.lower()
                if suffix not in (".wav", ".flac"):
                    raise ValueError("Score render output must end with .wav or .flac")
                fmt = suffix[1:]
                if explicit_format is not None and explicit_format != fmt:
                    raise ValueError(
                        "Score render format must match the output suffix"
                    )
                base_name = "master"
                if destination.exists() and not overwrite:
                    raise FileExistsError(destination)
                if not destination.parent.is_dir():
                    raise ValueError(
                        f"Output directory does not exist: {destination.parent}"
                    )

            def run():
                if stop.is_set():
                    raise InterruptedError("Render cancelled")
                progress.update(phase="rendering", total=plan.cue_length_samples)
                result = scoring_render.render_plan_audio(plan, seed=seed)
                if stop.is_set():
                    raise InterruptedError("Render cancelled")
                summary = scoring_render.render_plan_summary(result)
                if delivery:
                    report = scoring_render.export_delivery(
                        result,
                        destination,
                        base_name=base_name,
                        format=fmt,
                        score=score,
                        performance=performance,
                    )
                    progress.update(
                        phase="finished",
                        rendered=plan.cue_length_samples,
                        total=plan.cue_length_samples,
                    )
                    return {
                        "output": str(destination),
                        "kind": "score_delivery",
                        "source": source_meta,
                        "plan_id": plan.id,
                        "summary": summary,
                        "report": report.model_dump(mode="json"),
                        "written": {
                            "master": report.master_file,
                            "manifest": report.manifest_file,
                            "directory": str(destination),
                        },
                    }
                checksum, size = scoring_audio_io.write_audio_file(
                    destination,
                    result.master,
                    format=fmt,
                    sample_rate=plan.sample_rate,
                )
                progress.update(
                    phase="finished",
                    rendered=plan.cue_length_samples,
                    total=plan.cue_length_samples,
                )
                return {
                    "output": str(destination),
                    "kind": "score",
                    "source": source_meta,
                    "plan_id": plan.id,
                    "format": fmt,
                    "frames": int(result.master.shape[0]),
                    "sample_rate": plan.sample_rate,
                    "checksum": checksum,
                    "bytes": size,
                    "summary": summary,
                }

        else:
            raise ValueError("Render kind must be sequence, scene, remotion, score or sfx")

        with guard:
            tasks[job] = (pool.submit(run), stop, revision, progress)
        return {"id": job, "revision": revision}

    @app.tool()
    def jobs(job_id: str | None = None, cancel: bool = False) -> dict[str, Any]:
        """List session jobs or request cancellation by ID."""
        if cancel and not job_id:
            raise ValueError("Cancellation requires a job ID")
        with guard:
            selected = {job_id: tasks[job_id]} if job_id else tasks.copy()
        result = {}
        for key, (future, stop, revision, progress) in selected.items():
            if cancel:
                stop.set()
                future.cancel()
            entry = {"revision": revision, "progress": dict(progress)}
            if future.cancelled():
                entry["status"] = "cancelled"
            elif not future.done():
                entry["status"] = "running" if future.running() else "queued"
            elif error := future.exception():
                entry.update(
                    status="cancelled" if isinstance(error, InterruptedError) else "failed",
                    error=str(error),
                )
            else:
                entry.update(status="done", **future.result())
            result[key] = entry
        return result

    return app
