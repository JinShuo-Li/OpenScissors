"""Shared lazy module handles and session context for the MCP server."""

from __future__ import annotations

import copy
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from .._common import reject_json_constant


class _LazyModule:
    __slots__ = ("_name", "_module")

    def __init__(self, name: str):
        self._name = name
        self._module = None

    def __getattr__(self, attribute: str):
        module = self._module
        if module is None:
            module = importlib.import_module(self._name, "openscissors")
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


class ServerContext:
    """Project-bound state and shared helpers for the six MCP tool handlers."""

    def __init__(self, store: Any):
        self.store = store
        self.root = store.path.parent
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openscissors")
        self.tasks: dict[str, Any] = {}
        self.guard = Lock()
        self._instrument_index_cache = None

    def instruments_index(self):
        if self._instrument_index_cache is None:
            self._instrument_index_cache = scoring_instruments.build_default_index()
        return self._instrument_index_cache

    def local(self, name):
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Expected a path inside the project directory")
        return path

    def scoped(self, candidate):
        for asset in candidate.assets:
            if asset.path:
                self.local(asset.path)
            if asset.card:
                for line in asset.card.lines:
                    if line.font_file:
                        self.local(line.font_file)
        for seq in candidate.sequences:
            for style in seq.styles:
                if style.font_file:
                    self.local(style.font_file)
            for track in seq.tracks:
                for clip in track.clips:
                    if lut := clip.picture.grade.lut:
                        self.local(lut)

    def scene_target(self, spec: str, base: Path) -> tuple[Any, Path]:
        if not isinstance(spec, str) or not spec:
            raise ValueError("Scene path or id is required")
        candidates = [(base / spec).resolve()]
        root_candidate = (self.root / spec).resolve()
        if root_candidate not in candidates:
            candidates.append(root_candidate)
        for candidate in candidates:
            if not candidate.is_relative_to(self.root):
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

    @staticmethod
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

    @staticmethod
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

    def load_score_source(self, opts: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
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
            score_path = self.local(score_value)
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
                "score": score_path.relative_to(self.root).as_posix(),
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
            performance_path = self.local(performance_value)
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
            meta["performance"] = performance_path.relative_to(self.root).as_posix()
        else:
            performance = default_performance
        return score, performance, meta

    @staticmethod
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

    @staticmethod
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

    def score_plan_from_options(self, score: Any, performance: Any, opts: dict[str, Any]):
        include_worker = opts.get("include_worker", True)
        if not isinstance(include_worker, bool):
            raise ValueError("Scoring option include_worker must be a boolean")
        plan_id = opts.get("plan_id")
        if plan_id is not None and (not isinstance(plan_id, str) or not plan_id):
            raise ValueError("Scoring option plan_id must be a nonempty string")
        worker_buffer = self.score_int_option(opts, "worker_buffer", minimum=16)
        return scoring_render.build_render_plan(
            score,
            performance,
            plan_id=plan_id or f"plan-{score.id}",
            fps=self.rational_option(opts, "fps"),
            sample_rate=self.score_int_option(opts, "sample_rate", minimum=1),
            resolution=self.score_int_option(opts, "resolution", minimum=1),
            start_sample=self.score_int_option(opts, "start_sample", minimum=0),
            end_sample=self.score_int_option(opts, "end_sample", minimum=1),
            start_position=self.rational_option(opts, "start_position"),
            end_position=self.rational_option(opts, "end_position"),
            preroll_samples=self.score_int_option(opts, "preroll_samples", minimum=0),
            include_worker=include_worker,
            worker_buffer_size=worker_buffer if worker_buffer is not None else 256,
        )

    @staticmethod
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
