"""Deliver reproducible M4 brief workflows with real component stacks.

Each brief starts from ``examples/briefs.py`` synthetic sources and projects,
then authors deterministic synthetic observations, applies bundled components
through ordinary ``Store.commit_component`` edits, exercises brand tokens from
``STUDIO.md`` and records override/reapply/reset evidence. Generated projects
remain ordinary editable OpenScissors projects; no builder code is executed by
opening them.

    python examples/deliver_briefs.py demo/deliveries --seconds 4
    python examples/deliver_briefs.py demo/deliveries --only interview --seconds 2
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

from openscissors import ComponentEdit, Observation
from openscissors.components import load_studio
from openscissors.edit import AnalysisEdit, Captions, Mixdown
from openscissors.media import render
from openscissors.sound import GainKey, Mix
from openscissors.store import Store
from openscissors.timing import FrameRange

try:
    import briefs
except ImportError:  # pragma: no cover - direct checkout invocation fallback
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import briefs

__all__ = ["BRIEFS", "BRAND_PACKS", "generate", "main"]

BRIEFS = ("interview", "promo", "lecture", "research")
BRAND_PACKS = {
    "interview": "editorial",
    "promo": "cinematic",
    "lecture": "academic",
    "research": "broadcast",
}
OBS_PROVIDER = "synthetic-workflow-example"
OBS_VERSION = "1"
OBS_SETTINGS = "deterministic-authoring"


def _studio_text(pack: str, overrides: dict[str, str] | None = None) -> str:
    sections: dict[str, dict[str, Any]] = {"brand": {"pack": pack}}
    for key, value in (overrides or {}).items():
        section, _, name = key.partition(".")
        if not section or not name:
            raise ValueError(f"Studio override keys must be dotted: {key}")
        sections.setdefault(section, {})[name] = value
    lines = ["---"]
    for section in sorted(sections):
        lines.append(f"{section}:")
        names = sorted(sections[section])
        if section == "brand" and "pack" in names:
            names = ["pack", *(name for name in names if name != "pack")]
        for name in names:
            value = sections[section][name]
            rendered = json.dumps(value) if isinstance(value, str) else value
            lines.append(f"  {name}: {rendered}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _write_studio(folder: Path, pack: str, overrides: dict[str, str] | None = None):
    text = _studio_text(pack, overrides)
    (folder / "STUDIO.md").write_text(text, encoding="utf8")
    return text


def _studio_snapshot(folder: Path) -> dict[str, Any]:
    tokens = load_studio(folder)
    prefixes = (
        "brand.",
        "caption.",
        "color.",
        "type.",
        "safe.",
        "layout.",
        "audio.",
    )
    return {
        key: tokens[key]
        for key in sorted(tokens)
        if key.startswith(prefixes)
    }


def _fps_number(fps: Any) -> int | float:
    if isinstance(fps, Fraction):
        return int(fps) if fps.denominator == 1 else float(fps)
    return fps


def _duration_frames(project) -> int:
    sequence = project.sequence("main")
    ends = [
        clip.span.end
        for track in sequence.tracks
        for clip in track.clips
    ]
    return max(ends, default=0)


def _track(project, track_id: str):
    for track in project.sequence("main").tracks:
        if track.id == track_id:
            return track
    raise KeyError(f"Unknown track: {track_id}")


def _clip(project, clip_id: str):
    for track in project.sequence("main").tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                return track, clip
    raise KeyError(f"Unknown clip: {clip_id}")


def _style_color(project, style_name: str) -> str:
    sequence = project.sequence("main")
    for style in sequence.styles:
        if style.name == style_name:
            return style.color
    raise KeyError(f"Unknown caption style: {style_name}")


def _style_margin(project, style_name: str) -> int:
    sequence = project.sequence("main")
    for style in sequence.styles:
        if style.name == style_name:
            return style.margin
    raise KeyError(f"Unknown caption style: {style_name}")


def _preview_range(project, preferred: FrameRange) -> FrameRange:
    duration = _duration_frames(project)
    if duration <= 1:
        raise ValueError("Timeline is too short to render a preview")
    end = min(preferred.end, duration)
    start = min(preferred.start, end - 1)
    start = max(0, start)
    if end <= start:
        start, end = 0, min(duration, max(1, duration))
    return FrameRange(start=start, end=end)


def _leveling_levels(project, track_id: str) -> dict[str, list[dict[str, Any]]]:
    track = _track(project, track_id)
    base_values = (-24.0, -18.0, -22.0)
    levels: dict[str, list[dict[str, Any]]] = {}
    for index, clip in enumerate(sorted(track.clips, key=lambda item: item.span.start)):
        start, end = clip.span.start, clip.span.end
        length = end - start
        if length >= 3:
            frames = [start, start + length // 2, end - 1]
        elif length == 2:
            frames = [start, end - 1]
        else:
            frames = [start]
        frames = sorted(set(frames))
        levels[clip.id] = [
            {
                "frame": frame,
                "rms_db": base_values[(index + point) % len(base_values)],
            }
            for point, frame in enumerate(frames)
        ]
    return levels


def _scale_frames(pairs_at_sixty: list[tuple[int, int, str]], length: int, start: int):
    scaled = []
    for offset, (start_sixty, end_sixty, text) in enumerate(pairs_at_sixty):
        left = max(0, min(length, round(Fraction(start_sixty * length, 60))))
        right = max(0, min(length, round(Fraction(end_sixty * length, 60))))
        if right <= left:
            right = min(length, left + 1)
        scaled.append((left + start, right + start, text, offset))
    return scaled


def _word_observations(
    prefix: str,
    asset: str,
    fps: int,
    length: int,
    phrases: list[tuple[str, list[tuple[int, int, str]]]],
) -> list[Observation]:
    observations = []
    index = 0
    for speaker, words in phrases:
        for start_sixty, end_sixty, text in words:
            index += 1
            scaled = _scale_frames([(start_sixty, end_sixty, text)], length, 0)
            start, end, _, _ = scaled[0]
            observations.append(
                Observation(
                    id=f"{prefix}-word-{index:02d}",
                    kind="word",
                    asset=asset,
                    start=Fraction(start, fps),
                    end=Fraction(end, fps),
                    text=text,
                    speaker=speaker,
                    confidence=1.0,
                    provider=OBS_PROVIDER,
                    version=OBS_VERSION,
                    settings=OBS_SETTINGS,
                    manual=True,
                )
            )
    return observations


def _beat_observation(prefix: str, asset: str, index: int, at: Fraction) -> Observation:
    return Observation(
        id=f"{prefix}-beat-{index:02d}",
        kind="beat",
        asset=asset,
        start=at,
        text="synthetic beat",
        confidence=1.0,
        provider=OBS_PROVIDER,
        version=OBS_VERSION,
        settings=OBS_SETTINGS,
        manual=True,
    )


def _analysis_edit(asset: str, observations: list[Observation]) -> AnalysisEdit:
    return AnalysisEdit(
        asset=asset,
        stream="audio",
        provider=OBS_PROVIDER,
        version=OBS_VERSION,
        settings=OBS_SETTINGS,
        observations=tuple(observations),
        replace=True,
    )


def _fallback_hints(result: dict[str, Any]) -> list[dict[str, Any]]:
    hints = []
    for hint in result.get("hints", []):
        if not hint.get("fallback"):
            continue
        hints.append(
            {
                "kind": hint.get("kind"),
                "reason": hint.get("reason"),
                "details": hint.get("details", {}),
            }
        )
    return hints


def _fallback_flag(result: dict[str, Any]) -> bool:
    metadata = result.get("metadata") or {}
    if metadata.get("fallback"):
        return True
    for key in (
        "missing_translations",
        "missing_beats",
        "missing_speakers",
        "missing_levels",
        "missing_lines",
    ):
        value = metadata.get(key)
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, (list, dict, str)) and len(value) > 0:
            return True
    fallback_count = metadata.get("fallback_count")
    if isinstance(fallback_count, int) and fallback_count > 0:
        return True
    return bool(_fallback_hints(result))


class _Workflow:
    def __init__(
        self,
        root: Path,
        name: str,
        seconds: int,
        *,
        render_preview: bool,
        overwrite: bool,
    ):
        self.root = root
        self.name = name
        self.seconds = seconds
        self.render_preview = render_preview
        self.overwrite = overwrite
        self.folder = root / name
        self.pack = BRAND_PACKS[name]
        if self.folder.exists():
            if not overwrite:
                raise FileExistsError(f"Brief folder already exists: {self.folder}")
            shutil.rmtree(self.folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        if seconds < 1:
            raise ValueError("seconds must be at least 1")
        self.project, self.brief_selection = briefs.BRIEFS[name](self.folder, seconds)
        self.store = Store(self.folder / "project.osc.json")
        if self.store.path.exists():
            self.store.path.unlink()
        self.store.create(self.project)
        self.steps: list[dict[str, Any]] = []
        self.ordinary_commits: list[dict[str, Any]] = []
        self.overrides: list[dict[str, Any]] = []
        self.resets: list[dict[str, Any]] = []
        self.brand_change: dict[str, Any] | None = None
        self.manual_override: dict[str, Any] | None = None
        self.manual_cue_override: dict[str, Any] | None = None
        self.reset_evidence: dict[str, Any] | None = None
        self.fallback_playbook: dict[str, str] = {}
        self.initial_revision = self.store.load().revision
        self.observations_revision: int | None = None
        self.studio_initial = _write_studio(self.folder, self.pack)

    @property
    def fps(self) -> int:
        return self.project.sequence("main").fps

    @property
    def length(self) -> int:
        return _duration_frames(self.project)

    def load(self):
        return self.store.load()

    def write_studio(self, overrides: dict[str, str] | None = None) -> str:
        return _write_studio(self.folder, self.pack, overrides)

    def record_observations(self, edits: list[AnalysisEdit]) -> None:
        if not edits:
            return
        self.store.commit(*edits)
        self.observations_revision = self.store.load().revision

    def component(
        self,
        component: str,
        instance: str,
        *,
        preset: str | None = "default",
        selection: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        tokens: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        action: str = "apply",
        reset: tuple[str, ...] = (),
        note: str = "",
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "op": "component",
            "component": component,
            "instance": instance,
            "action": action,
        }
        if preset is not None:
            kwargs["preset"] = preset
        if selection is not None:
            kwargs["selection"] = selection
        if params is not None:
            kwargs["params"] = params
        if tokens is not None:
            kwargs["tokens"] = tokens
        if inputs is not None:
            kwargs["inputs"] = inputs
        if reset:
            kwargs["reset"] = reset
        edit = ComponentEdit(**kwargs)
        project, result = self.store.commit_component(edit)
        self.project = project
        step = {
            "component": result.get("component", component),
            "instance": result.get("instance", {}).get("id", instance),
            "version": result.get("version"),
            "preset": result.get("preset", preset),
            "action": action,
            "revision": result.get("revision"),
            "changed": result.get("changed", True),
            "params": result.get("params", params or {}),
            "selection_requested": (
                edit.selection.model_dump(mode="json")
                if "selection" in edit.model_fields_set
                else None
            ),
            "inputs_requested": edit.inputs,
            "tokens_requested": edit.tokens,
            "updated": result.get("updated", []),
            "overrides": result.get("overrides", []),
            "reset": result.get("reset", []),
            "operations": [
                operation.get("op")
                for operation in result.get("operations", [])
            ],
            "hints": result.get("hints", []),
            "fallback": _fallback_flag(result),
            "fallback_hints": _fallback_hints(result),
            "metadata": result.get("metadata", {}),
        }
        if note:
            step["note"] = note
        self.steps.append(step)
        for entry in step["overrides"]:
            self.overrides.append(
                {
                    "component": step["component"],
                    "instance": step["instance"],
                    "action": action,
                    "revision": step["revision"],
                    "path": entry.get("path"),
                    "current": entry.get("current"),
                    "generated": entry.get("generated"),
                    "retained": entry.get("retained"),
                    "restored": entry.get("restored"),
                }
            )
        for entry in step["reset"]:
            self.resets.append(
                {
                    "component": step["component"],
                    "instance": step["instance"],
                    "action": action,
                    "revision": step["revision"],
                    "entry": entry,
                }
            )
        return step

    def ordinary(self, description: str, operation) -> dict[str, Any]:
        before = self.store.load().revision
        project = self.store.commit(operation)
        self.project = project
        record = {
            "description": description,
            "operation": getattr(operation, "op", type(operation).__name__),
            "before_revision": before,
            "after_revision": project.revision,
            "changed": project.revision != before,
        }
        self.ordinary_commits.append(record)
        return record

    def manual_music_gain_keys(self) -> dict[str, Any]:
        project = self.load()
        track = _track(project, "music")
        duration = _duration_frames(project)
        manual_keys = (
            GainKey(at=Fraction(0), gain_db=-2.5),
            GainKey(at=Fraction(duration, self.fps), gain_db=-2.5),
        )
        settings = Mix.model_validate(
            {
                **track.mix.model_dump(mode="python"),
                "gain_keys": [
                    {"at": key.at, "gain_db": key.gain_db}
                    for key in manual_keys
                ],
            }
        )
        commit_record = self.ordinary(
            "Manual music gain-key override for audio.duck",
            Mixdown(
                track="music",
                settings=settings,
                muted=track.muted,
                duck_by=track.duck_by,
            ),
        )
        path = "sequences/main/tracks/music/mix/gain_keys"
        return {
            "path": path,
            "ordinary_edit": "Mixdown",
            "manual_values": settings.model_dump(mode="json")["gain_keys"],
            "commit": commit_record,
        }

    def manual_cue_text(self, style_name: str, suffix: str) -> dict[str, Any]:
        project = self.load()
        sequence = project.sequence("main")
        cue = next(
            (item for item in sequence.cues if item.style == style_name and item.id),
            None,
        )
        if cue is None:
            raise ValueError(f"No generated cue found for style {style_name}")
        before_text = cue.text
        manual_text = f"{before_text} {suffix}".strip()
        updated_cues = tuple(
            item.model_copy(update={"text": manual_text})
            if item.id == cue.id
            else item
            for item in sequence.cues
        )
        commit_record = self.ordinary(
            f"Manual cue text override for {cue.id}",
            Captions(sequence="main", cues=updated_cues),
        )
        return {
            "path": f"sequences/main/cues/{cue.id}/text",
            "cue_id": cue.id,
            "style": style_name,
            "before": before_text,
            "after": manual_text,
            "commit": commit_record,
        }

    def manual_style_value(self, style_name: str, field: str, value: Any) -> dict[str, Any]:
        project = self.load()
        sequence = project.sequence("main")
        before_value = None
        updated_styles = []
        for style in sequence.styles:
            if style.name == style_name:
                before_value = getattr(style, field)
                updated_styles.append(style.model_copy(update={field: value}))
            else:
                updated_styles.append(style)
        if before_value is None:
            raise KeyError(f"Unknown caption style: {style_name}")
        commit_record = self.ordinary(
            f"Manual style {field} override for {style_name}",
            Captions(
                sequence="main",
                cues=sequence.cues,
                styles=tuple(updated_styles),
            ),
        )
        return {
            "path": f"sequences/main/styles/{style_name}/{field}",
            "style": style_name,
            "field": field,
            "before": before_value,
            "after": value,
            "commit": commit_record,
        }

    def reapply_with_brand_change(
        self,
        *,
        token: str,
        value: str,
        component: str,
        instance: str,
        style_name: str,
        inputs: dict[str, Any],
        note: str,
    ) -> dict[str, Any]:
        before_project = self.load()
        before_studio = _studio_snapshot(self.folder)
        style_before = _style_color(before_project, style_name)
        self.write_studio({token: value})
        after_studio = _studio_snapshot(self.folder)
        step = self.component(
            component,
            instance,
            preset=None,
            inputs=inputs,
            action="reapply",
            note=note,
        )
        after_project = self.load()
        style_after = _style_color(after_project, style_name)
        change = {
            "token": token,
            "explicit_value": value,
            "studio_file": "STUDIO.md",
            "brand_pack": self.pack,
            "before_token_value": before_studio.get(token),
            "after_token_value": after_studio.get(token),
            "component": component,
            "instance": instance,
            "action": "reapply",
            "revision": step["revision"],
            "style": style_name,
            "style_color_before": style_before,
            "style_color_after": style_after,
            "style_changed": style_before != style_after,
            "inputs_passed": inputs,
            "overrides": step["overrides"],
        }
        self.brand_change = change
        return change

    def finalize(self, *, decisions: dict[str, Any], known_limits: list[str]) -> dict[str, Any]:
        project = self.load()
        duration = _duration_frames(project)
        preview_range = _preview_range(project, self.brief_selection)
        render_info: dict[str, Any] = {
            "rendered": False,
            "preview": False,
            "path": None,
            "frames": 0,
            "range": preview_range.model_dump(mode="json"),
            "reason": "--no-render",
        }
        if self.render_preview:
            preview_path = self.folder / "preview.mp4"
            plan = render(
                project,
                "main",
                preview_path,
                root=self.folder,
                window=preview_range,
                preview=True,
                overwrite=True,
            )
            frames = plan.window.length
            if not preview_path.is_file() or preview_path.stat().st_size == 0:
                raise RuntimeError(f"Preview render produced no file: {preview_path}")
            if frames <= 0:
                raise RuntimeError("Preview render reported zero frames")
            render_info = {
                "rendered": True,
                "preview": True,
                "path": "preview.mp4",
                "frames": frames,
                "bytes": preview_path.stat().st_size,
                "range": preview_range.model_dump(mode="json"),
                "reason": None,
            }
        sequence = project.sequence("main")
        observation_counts: dict[str, int] = {}
        for observation in project.observations:
            observation_counts[observation.kind] = (
                observation_counts.get(observation.kind, 0) + 1
            )
        selection_payload = {
            "kind": "synthetic",
            "brief": self.name,
            "seconds": self.seconds,
            "fps": _fps_number(sequence.fps),
            "width": sequence.width,
            "height": sequence.height,
            "duration_frames": duration,
            "brief_selection": self.brief_selection.model_dump(mode="json"),
            "preview_range": preview_range.model_dump(mode="json"),
            "render": render_info,
            "brand_pack": self.pack,
            "studio": "STUDIO.md",
            "observations": {
                "provider": OBS_PROVIDER,
                "version": OBS_VERSION,
                "settings": OBS_SETTINGS,
                "count": len(project.observations),
                "by_kind": dict(sorted(observation_counts.items())),
                "ids": sorted(observation.id for observation in project.observations),
            },
            "component_instances": [
                {
                    "id": instance.id,
                    "component": instance.component,
                    "version": instance.version,
                    "preset": instance.preset,
                }
                for instance in project.components
            ],
            "tracks": [
                {
                    "id": track.id,
                    "kind": track.kind,
                    "clips": [
                        {
                            "id": clip.id,
                            "asset": clip.asset,
                            "start": clip.span.start,
                            "end": clip.span.end,
                            "source_in": str(clip.source_in),
                            "rate": str(clip.rate),
                        }
                        for clip in track.clips
                    ],
                }
                for track in sequence.tracks
            ],
            "cues": [
                {
                    "id": cue.id,
                    "start": cue.span.start,
                    "end": cue.span.end,
                    "text": cue.text,
                    "style": cue.style,
                    "speaker": cue.speaker,
                }
                for cue in sequence.cues
            ],
            "styles": [
                {
                    "name": style.name,
                    "font": style.font,
                    "color": style.color,
                    "size": style.size,
                    "margin": style.margin,
                    "margin_x": style.margin_x,
                }
                for style in sequence.styles
            ],
        }
        selection_path = self.folder / "selection.json"
        selection_path.write_text(
            json.dumps(selection_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf8",
        )
        files = [
            "STUDIO.md",
            "project.osc.json",
            "selection.json",
            "report.json",
        ]
        if render_info["rendered"]:
            files.append("preview.mp4")
        fallback_steps = [
            {
                "component": step["component"],
                "instance": step["instance"],
                "action": step["action"],
                "revision": step["revision"],
                "fallback_hints": step["fallback_hints"],
            }
            for step in self.steps
            if step["fallback"]
        ]
        full_report = {
            "kind": "synthetic",
            "label": "synthetic",
            "brief": self.name,
            "seconds": self.seconds,
            "fps": _fps_number(sequence.fps),
            "width": sequence.width,
            "height": sequence.height,
            "duration_frames": duration,
            "brief_selection": self.brief_selection.model_dump(mode="json"),
            "preview_range": preview_range.model_dump(mode="json"),
            "brand": {
                "pack": self.pack,
                "studio": "STUDIO.md",
                "studio_initial": self.studio_initial,
                "studio_final": (self.folder / "STUDIO.md").read_text(encoding="utf8"),
                "resolved_tokens": _studio_snapshot(self.folder),
                "token_change": self.brand_change,
            },
            "observations": {
                "provider": OBS_PROVIDER,
                "version": OBS_VERSION,
                "settings": OBS_SETTINGS,
                "count": len(project.observations),
                "by_kind": dict(sorted(observation_counts.items())),
                "revision": self.observations_revision,
            },
            "component_stack": [
                f"{step['component']}:{step['instance']}"
                for step in self.steps
            ],
            "steps": self.steps,
            "revisions": {
                "initial": self.initial_revision,
                "observations": self.observations_revision,
                "final": project.revision,
                "component_commits": len(self.steps),
                "ordinary_commits": len(self.ordinary_commits),
            },
            "ordinary_commits": self.ordinary_commits,
            "manual_override": self.manual_override,
            "manual_cue_override": self.manual_cue_override,
            "reset_evidence": self.reset_evidence,
            "overrides": self.overrides,
            "reset": self.resets,
            "fallbacks": fallback_steps,
            "fallback_playbook": self.fallback_playbook,
            "decisions": decisions,
            "render": render_info,
            "selection_manifest": "selection.json",
            "files": files,
            "known_limits": known_limits,
        }
        (self.folder / "report.json").write_text(
            json.dumps(full_report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf8",
        )
        summary = dict(full_report)
        dropped = {"metadata", "hints", "updated", "tokens_requested"}
        summary["steps"] = [
            {key: value for key, value in step.items() if key not in dropped}
            for step in full_report["steps"]
        ]
        return summary


def _interview(workflow: _Workflow) -> dict[str, Any]:
    fps = workflow.fps
    length = workflow.length
    words = _word_observations(
        "interview",
        "mic",
        fps,
        length,
        [
            ("Host", [(4, 7, "Meet"), (7, 11, "the"), (11, 15, "host.")]),
            ("Host", [(17, 22, "Build"), (22, 31, "with"), (31, 39, "motion.")]),
            ("Host", [(53, 56, "Stay"), (56, 59, "curious.")]),
        ],
    )
    workflow.record_observations([_analysis_edit("mic", words)])
    # Clear the brief's placeholder cue through an ordinary edit; generated
    # bilingual cues replace it with measured styles and source links.
    workflow.ordinary(
        "Clear placeholder cue before caption delivery",
        Captions(sequence="main", cues=()),
    )
    workflow.component(
        "dialogue.tighten",
        "tighten",
        preset="interview",
        selection={},
        params={
            "max_gap_ms": 400,
            "target_gap_ms": 200,
            "handle_ms": 100,
            "fade_ms": 20,
            "keep_speaker_handoffs": True,
            "keep_laughter": True,
            "keep_breaths": True,
        },
        note="Extract the authored pause after the cut across all tracks.",
    )
    broll_track = _track(workflow.load(), "V2")
    broll_clip = sorted(broll_track.clips, key=lambda item: item.span.start)[0]
    workflow.component(
        "color.backlit_face",
        "backlit",
        selection={"clips": ["mc.video.0"]},
        inputs={
            "analysis": {
                "subject_luma": 0.32,
                "background_luma": 0.68,
                "subject_region": [0.32, 0.15, 0.36, 0.5],
            }
        },
        params={
            "target_gap_fraction": 0.65,
            "correction_strength": 0.8,
            "max_exposure_stops": 1.5,
        },
        note="Deterministic synthetic luma analysis avoids media decode.",
    )
    workflow.component(
        "color.match",
        "match",
        preset="gentle",
        selection={"roles": {"reference": "mc.video.0", "target": "mc.video"}},
        params={
            "match_exposure": True,
            "match_balance": True,
            "match_saturation": True,
            "exposure_strength": 0.7,
            "balance_strength": 0.6,
            "saturation_strength": 0.5,
            "sample_frames": 5,
        },
        note="Match camera 1 against the reference camera on synthetic media.",
    )
    workflow.component(
        "color.film_contrast",
        "contrast",
        selection={"tracks": ["mc.video"]},
        params={
            "strength": 0.35,
            "toe_lift": 0.01,
            "shoulder_rolloff": 0.02,
            "saturation": 1.03,
        },
    )
    workflow.component(
        "color.soft_diffusion",
        "diffusion",
        preset="gentle",
        selection={"clips": [broll_clip.id]},
        params={"amount": 0.18, "radius": 0.02},
        note="B-roll stays soft while the interview cameras get matched grading.",
    )
    workflow.component(
        "audio.cleanup",
        "cleanup",
        selection={"tracks": ["mc.master"]},
        params={
            "highpass_hz": 80,
            "denoise": True,
            "low_eq_db": -1.0,
            "presence_eq_db": 1.0,
            "high_eq_db": 0.5,
        },
    )
    workflow.component(
        "audio.deess",
        "deess",
        selection={"tracks": ["mc.master"]},
        params={"attenuation_db": 3.5},
    )
    workflow.component(
        "audio.leveling",
        "leveling",
        preset="podcast",
        selection={"roles": {"voice": "mc.master"}},
        params={
            "target_db": -18.0,
            "min_gain_db": -12.0,
            "max_gain_db": 12.0,
            "gate_db": -50.0,
        },
        note=(
            "Decode synthetic mic media after tightening; the split first clip ID "
            "matches the track ID so explicit clip-keyed inputs.levels would be ambiguous."
        ),
    )
    workflow.component(
        "audio.duck",
        "duck",
        preset="interview",
        selection={"roles": {"voice": "mc.master", "music": "music"}},
        params={
            "lead_ms": 100,
            "attack_ms": 80,
            "reduction_db": 8.0,
            "hold_ms": 250,
            "release_ms": 600,
        },
        note="Duck music from authored word observations on the tightened voice.",
    )
    music_override = workflow.manual_music_gain_keys()
    duck_update = workflow.component(
        "audio.duck",
        "duck",
        preset=None,
        params={"reduction_db": 10.0},
        action="update",
        note="Update duck strength while retaining the manual music gain-key override.",
    )
    music_track = _track(workflow.load(), "music")
    manual_keys = music_track.mix.model_dump(mode="json")["gain_keys"]
    music_override.update(
        {
            "component": "audio.duck",
            "instance": "duck",
            "action": "update",
            "update_params": {"reduction_db": 10.0},
            "update_revision": duck_update["revision"],
            "report_overrides": duck_update["overrides"],
            "final_values": manual_keys,
            "preserved": (
                len(manual_keys) == len(music_override["manual_values"])
                and all(
                    item["gain_db"] == -2.5 for item in manual_keys
                )
            ),
        }
    )
    workflow.manual_override = music_override
    workflow.component(
        "rhythm.still_push_pull",
        "push",
        preset="gentle",
        selection={"clips": ["mc.video.0"]},
        params={
            "start_scale": 1.0,
            "end_scale": 1.06,
            "start_x": 0.5,
            "start_y": 0.5,
            "end_x": 0.5,
            "end_y": 0.5,
            "ease": "in-out",
            "ensure_fill": True,
        },
        note="Gentle motion on the first camera clip; it still ends before the cut.",
    )
    translations = {
        "Meet the host.": "认识主持人",
        "Build with motion.": "用运动构建",
        "Stay curious.": "保持好奇",
    }
    workflow.component(
        "captions.bilingual",
        "bilingual",
        preset="compact",
        selection={},
        params={
            "primary_style": "InterviewPrimary",
            "secondary_style": "InterviewSecondary",
            "cue_prefix": "int",
            "line_width_fraction": 0.86,
            "max_lines": 2,
        },
        inputs={"translations": translations},
        note="Authored word observations produce primary and secondary cues.",
    )
    cue_override = workflow.manual_cue_text("InterviewPrimary", "— manual pass")
    workflow.manual_cue_override = cue_override
    brand_change = workflow.reapply_with_brand_change(
        token="caption.primary_color",
        value="#FFE08A",
        component="captions.bilingual",
        instance="bilingual",
        style_name="InterviewPrimary",
        inputs={"translations": translations},
        note="Reapply after STUDIO token change; retain the manual cue text override.",
    )
    cue_after = next(
        cue
        for cue in workflow.load().sequence("main").cues
        if cue.id == cue_override["cue_id"]
    )
    cue_override.update(
        {
            "reapply_revision": brand_change["revision"],
            "reapply_overrides": brand_change["overrides"],
            "final_text": cue_after.text,
            "preserved": cue_after.text == cue_override["after"],
        }
    )
    workflow.component(
        "captions.terminology",
        "terms",
        selection={},
        params={
            "glossary": {"motion": "A change in position over time"},
            "cue_prefix": "int-term",
            "max_callouts": 2,
            "emphasize": True,
        },
        note="Glossary callout from the existing bilingual primary cue text.",
    )
    workflow.component(
        "captions.word_emphasis",
        "emphasis",
        selection={},
        inputs={"keywords": ["host"]},
        params={"max_highlights": 2},
    )
    workflow.component(
        "captions.speaker_labels",
        "speakers",
        selection={},
        params={
            "labels": {"Host": "Host — OpenScissors"},
            "label_mode": "lead",
            "lead_ms": 1500,
        },
    )
    workflow.component(
        "graphics.opening_title",
        "title",
        selection={"range": {"start": 0, "end": min(15, workflow.length)}},
        params={
            "title": "OpenScissors Interview",
            "subtitle": "Synthetic workflow example",
            "kicker": "INTERVIEW",
            "fade_frames": 3,
            "scale_start": 0.98,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.lower_third",
        "lower",
        preset="interview",
        selection={"range": {"start": min(15, workflow.length), "end": min(30, workflow.length)}},
        params={
            "name": "Jin Shuo",
            "role": "Host / OpenScissors",
            "slide_frames": 4,
            "fade_frames": 3,
            "slide_distance": 0.12,
        },
    )
    workflow.fallback_playbook = {
        "missing_observations": (
            "dialogue.tighten, audio.duck and captions.bilingual request VAD/word tasks "
            "and either keep gaps/use clip spans or emit empty/primary-only cues with "
            "fallback hints; no review gate blocks ordinary editing."
        ),
        "missing_translation": (
            "captions.bilingual emits primary-only cues and reports missing_translations; "
            "supply inputs.translations and reapply."
        ),
        "missing_broll_clip": (
            "If a prior destructive extract removes the broll clip entirely, select the "
            "remaining V2 clip or detach/reapply color.soft_diffusion."
        ),
        "font_fallback": (
            "Caption styles resolve installed fonts through fontconfig/Pillow; missing "
            "glyphs select an installed fallback and are recorded in builder metadata "
            "(font_fallbacks). The exact fallback family depends on the host."
        ),
        "destructive_extract": (
            "dialogue.tighten emits RangeEdit extract; undo restores frames, while "
            "detach/delete only manages the component instance record."
        ),
    }
    return workflow.finalize(
        decisions={
            "story": (
                "Documentary interview: tighten a pause after the camera cut, clean and "
                "level voice, duck score under authored words, grade cameras against a "
                "reference and keep B-roll soft."
            ),
            "editorial_choices": (
                "User asked for one continuous interview selection; opening title and "
                "lower third are placed at the head while the selected preview range "
                "starts at the cut. Judgement calls: exact luma gap, matching strengths, "
                "diffusion amount and title copy."
            ),
            "automation_boundary": (
                "Observation authoring, component expansion, ownership/override merging, "
                "brand token resolution and preview rendering are mechanically verified. "
                "Creative framing, copy, match strengths and visual polish are editorial "
                "judgement on real footage."
            ),
        },
        known_limits=[
            "Synthetic 320x180 charts and tones only; no real-footage quality claim.",
            "CJK glyph rendering depends on fonts installed on the host via fontconfig.",
            "Preview uses the software compositor over the brief's selected range; it is not a full-length export or a real-time benchmark.",
            "Opening title/lower third cards sit at 0..15 and 15..30; the preview range starts at the cut, so at seconds=2 it shows the lower third and at seconds=4 it shows neither, while both remain editable clips on their own tracks.",
        ],
    )


def _promo(workflow: _Workflow) -> dict[str, Any]:
    fps = workflow.fps
    length = workflow.length
    music_beats = [round(index * length / 8) for index in range(8)]
    observations = [
        _beat_observation(
            "promo",
            "music",
            index + 1,
            Fraction(frame, fps),
        )
        for index, frame in enumerate(music_beats)
    ]
    observations.append(
        _beat_observation("promo-cam0", "cam0", 1, Fraction(1, 2))
    )
    workflow.record_observations(
        [
            _analysis_edit("music", observations[: len(music_beats)]),
            _analysis_edit("cam0", observations[len(music_beats) :]),
        ]
    )
    step = workflow.component(
        "rhythm.beat_montage",
        "montage",
        selection={},
        inputs={
            "beats": [index * (length // 6) for index in range(7)],
            "sources": [
                {"asset": "cam0", "source_in_frames": 12},
                {"asset": "cam1", "source_in_frames": 12},
                {"asset": "cam2", "source_in_frames": 12},
                {"asset": "cam3", "source_in_frames": 12},
            ],
        },
        params={"beats_per_shot": 1, "max_shots": 6, "min_shot_frames": 1},
        note="Build six full-coverage shots from explicit beat boundaries and four cameras.",
    )
    montage_track = step["metadata"]["track"]
    shot_ids = step["metadata"]["clip_ids"]
    step = workflow.component(
        "motion.ramp",
        "ramp",
        preset="output-length",
        selection={"tracks": [montage_track], "clips": [shot_ids[0]]},
        params={
            "mode": "output_length",
            "slow_rate": 0.5,
            "edge_rate": 1.0,
            "max_knots": 2,
            "ripple": True,
        },
        note="Beat observation on cam0 at 0.5s anchors the speed ramp on shot 1.",
    )
    transition_specs = [
        (
            "transitions.directional_wipe",
            "wipe",
            "default",
            shot_ids[1],
            {"frames": 4, "direction": "left-to-right", "feather": 0.04, "ease": "linear", "blend": "display"},
        ),
        (
            "transitions.whip_pan",
            "whip",
            "default",
            shot_ids[2],
            {"frames": 4, "direction": "left-to-right", "motion_blur": 0.55, "ease": "in-out", "blend": "display"},
        ),
        (
            "transitions.luma_reveal",
            "luma",
            "quick",
            shot_ids[3],
            {"frames": 4, "ease": "smooth", "blend": "display"},
        ),
        (
            "transitions.dip_to_color",
            "dip",
            "default",
            shot_ids[4],
            {"frames": 4, "color": "#0A0B0E", "ease": "smooth", "blend": "linear"},
        ),
    ]
    for component, instance, preset, clip_id, params in transition_specs:
        workflow.component(
            component,
            instance,
            preset=preset,
            selection={"tracks": [montage_track], "clips": [clip_id]},
            params=params,
            note=f"Transition on the incoming cut into {clip_id}.",
        )
    workflow.component(
        "transitions.foreground_occlusion",
        "occlusion",
        selection={"tracks": [montage_track], "clips": [shot_ids[5]]},
        params={
            "lead_frames": 3,
            "hold_frames": 2,
            "tail_frames": 3,
            "ease": "in-out",
            "color": "#111111",
        },
        note="Sweep an occluder card over the cut into the final shot.",
    )
    workflow.component(
        "color.film_contrast",
        "contrast",
        selection={"tracks": [montage_track]},
        params={
            "strength": 0.55,
            "toe_lift": 0.015,
            "shoulder_rolloff": 0.03,
            "saturation": 1.06,
        },
    )
    workflow.component(
        "color.halation",
        "halation",
        preset="subtle",
        selection={"tracks": [montage_track]},
        params={"amount": 0.25, "threshold": 0.72, "radius": 0.04},
    )
    workflow.component(
        "color.grain",
        "grain",
        preset="fine",
        selection={"tracks": [montage_track]},
        params={"amount": 0.05, "seed": 7},
    )
    lyric_lines = ["Hold the light", "Sing it twice"]
    workflow.component(
        "captions.lyrics",
        "lyrics",
        preset="ballad",
        selection={},
        inputs={"lines": lyric_lines},
        params={
            "style_name": "Lyrics",
            "cue_prefix": "lyric",
            "beats_per_line": 4,
            "source": "auto",
        },
        note="Beat observations on the music track time two lyric lines before cutting the music.",
    )
    workflow.reapply_with_brand_change(
        token="caption.lyrics_color",
        value="#FFD166",
        component="captions.lyrics",
        instance="lyrics",
        style_name="Lyrics",
        inputs={"lines": lyric_lines},
        note=(
            "Reapply lyric style after the STUDIO token override; captions.lyrics "
            "declares its own built-in lyrics color token, so the explicit STUDIO "
            "value must name that token to win."
        ),
    )
    workflow.component(
        "captions.word_emphasis",
        "emphasis",
        selection={},
        inputs={"keywords": ["light"]},
        params={"max_highlights": 2},
    )
    workflow.component(
        "audio.shortening",
        "shorten",
        preset="default",
        selection={"roles": {"music": "music"}},
        params={
            "target_end_frame": 3 * length // 4,
            "beats_per_phrase": 1,
            "join_fade_frames": 2,
            "ripple": False,
        },
        note="Shorten the score on observation beats before mastering.",
    )
    workflow.component(
        "audio.mastering",
        "master",
        selection={},
        params={
            "target_lufs": -18.0,
            "gain_db": -1.0,
            "compress": True,
            "limit": True,
            "eq_low_db": 0.5,
            "eq_presence_db": 1.5,
            "eq_high_db": 0.5,
        },
        note="Master bus targets cinematic loudness with modest tonal shaping.",
    )
    workflow.component(
        "graphics.opening_title",
        "title",
        preset="cinematic",
        selection={"range": {"start": 0, "end": max(1, length // 4)}},
        params={
            "title": "OpenScissors Promo",
            "subtitle": "Cut to the beat",
            "kicker": "SYNTHETIC PROMO",
            "fade_frames": 3,
            "scale_start": 0.96,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.chapter_card",
        "chapter",
        preset="documentary",
        selection={"range": {"start": length // 4, "end": length // 2}},
        params={
            "number": "01",
            "title": "Build in motion",
            "subtitle": "Beat-driven montage",
            "fade_frames": 3,
            "scale_start": 0.97,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.data_counter",
        "energy",
        preset="percent",
        selection={"range": {"start": length // 2, "end": 3 * length // 4}},
        params={
            "start_value": 0.0,
            "end_value": 100.0,
            "steps": 4,
            "prefix": "",
            "suffix": "%",
            "label": "Energy",
            "decimals": 0,
            "grouping": True,
        },
    )
    workflow.component(
        "graphics.rolling_credits",
        "credits",
        preset="default",
        selection={"range": {"start": 3 * length // 4, "end": length}},
        params={
            "lines": [
                "OpenScissors",
                "Synthetic promo workflow",
                "Beat montage · ramp · transitions · color · sound",
            ],
            "start_y": 1.4,
            "end_y": -0.4,
            "fade_frames": 3,
            "ease": "linear",
        },
    )
    workflow.fallback_playbook = {
        "missing_beats": (
            "rhythm.beat_montage and captions.lyrics emit no-op fallbacks with beat-grid "
            "task hints; motion.ramp uses evenly spaced knots unless observation beats are "
            "exported. No silent guess is presented as measured rhythm."
        ),
        "speech_missing_for_duck": (
            "Not used in promo: there is no voice track; music is story-led and only "
            "mastered/shortened."
        ),
        "transition_handles": (
            "Transitions shorten to feasible handle lengths with fallback hints or skip "
            "when allow_shorter=false."
        ),
        "duplicate_observation_occurrences": (
            "Lyrics run before audio.shortening so each music beat observation still maps "
            "to exactly one clip. After cutting a repeated clip, narrow clip/track "
            "selection or pass explicit inputs.spans/inputs.beats."
        ),
        "font_fallback": (
            "Title, lyric and counter fonts resolve from STUDIO tokens and installed "
            "fontconfig faces; exact fallback depends on the host."
        ),
    }
    return workflow.finalize(
        decisions={
            "story": (
                "Music-led synthetic promo: cut six beat-spaced shots from four camera "
                "sources, ramp the opening shot, place a different transition on each "
                "subsequent cut, add warm texture, lyric cues, score shortening, mastering "
                "and beat-timed graphics."
            ),
            "editorial_choices": (
                "Preview starts before the first beat cut and spans the middle of the piece; "
                "title, chapter, counter and credits each occupy a quarter of the timeline. "
                "Copy, ramp amount, transition choices and texture strength are editorial."
            ),
            "automation_boundary": (
                "Beat-to-shot mapping, transition handle selection, observation timing, "
                "ownership and preview frames are mechanically verified. Real music "
                "phrasing, motion taste and graphic hierarchy require editorial judgement."
            ),
        },
        known_limits=[
            "Synthetic charts and pulsed tones only; not a music-video quality claim.",
            "The preview range cannot show all four quarter-timeline graphics at seconds=4; opening title/chapter/counter/credits are generated and inspectable as ordinary cards.",
            "audio.shortening assumes observation beats form phrase boundaries; it produced a cut segment before mastering and does not intelligently preserve song structure beyond that arithmetic.",
            "Transition and ramp look tests are important on real footage; synthetic charts only prove mechanics and handle feasibility.",
            "Font rendering depends on hosts having suitable fonts installed.",
        ],
    )


def _lecture(workflow: _Workflow) -> dict[str, Any]:
    fps = workflow.fps
    length = workflow.length
    words = _word_observations(
        "lecture",
        "mic",
        fps,
        length,
        [
            (
                "Lecturer",
                [
                    (2, 7, "Welcome"),
                    (7, 11, "to"),
                    (11, 15, "the"),
                    (15, 23, "lecture."),
                ],
            ),
            (
                "Student",
                [
                    (24, 28, "What"),
                    (28, 31, "is"),
                    (31, 33, "a"),
                    (33, 38, "frame?"),
                ],
            ),
            (
                "Lecturer",
                [
                    (39, 41, "A"),
                    (41, 47, "moment"),
                    (47, 50, "in"),
                    (50, 56, "time."),
                ],
            ),
        ],
    )
    workflow.record_observations([_analysis_edit("mic", words)])
    workflow.ordinary(
        "Clear placeholder cue before bilingual lecture captions",
        Captions(sequence="main", cues=()),
    )
    workflow.component(
        "multiview.presenter_inset",
        "inset",
        preset="top-right",
        selection={"clips": ["presenter"]},
        params={
            "box": [0.68, 0.08, 0.26, 0.28],
            "focus": [0.5, 0.5],
            "corner_radius": 0.08,
            "shadow": True,
            "border_width": 0.01,
            "border_color": "#8FD3FF",
        },
        note="Move the full-frame presenter clip into a rounded top-right inset.",
    )
    workflow.component(
        "color.backlit_face",
        "backlit",
        selection={"clips": ["presenter"]},
        inputs={
            "analysis": {
                "subject_luma": 0.30,
                "background_luma": 0.66,
                "subject_region": [0.34, 0.22, 0.32, 0.45],
            }
        },
        params={
            "target_gap_fraction": 0.6,
            "correction_strength": 0.75,
            "gamma_weight": 0.6,
            "max_exposure_stops": 1.5,
        },
        note="Lift the presenter with a local mask; the slide track is not graded.",
    )
    workflow.component(
        "color.film_contrast",
        "slide_contrast",
        selection={"tracks": ["V1"]},
        params={
            "strength": 0.2,
            "toe_lift": 0.005,
            "shoulder_rolloff": 0.015,
            "saturation": 0.98,
        },
        note="Very light tone shaping on the synthetic slide track only.",
    )
    workflow.component(
        "audio.cleanup",
        "cleanup",
        selection={"tracks": ["A1"]},
        params={
            "highpass_hz": 90,
            "denoise": True,
            "low_eq_db": -0.5,
            "presence_eq_db": 1.5,
            "high_eq_db": 0.0,
        },
    )
    workflow.component(
        "audio.deess",
        "deess",
        selection={"tracks": ["A1"]},
        params={"attenuation_db": 3.0},
    )
    workflow.component(
        "audio.leveling",
        "leveling",
        preset="podcast",
        selection={"roles": {"voice": "A1"}},
        inputs={"levels": _leveling_levels(workflow.load(), "A1")},
        params={
            "target_db": -18.0,
            "min_gain_db": -12.0,
            "max_gain_db": 12.0,
        },
    )
    translations = {
        "Welcome to the lecture.": "欢迎来到讲座",
        "What is a frame?": "什么是帧？",
        "A moment in time.": "时间中的一个瞬间",
    }
    workflow.component(
        "captions.bilingual",
        "bilingual",
        preset="lecture",
        selection={},
        params={
            "primary_style": "LecturePrimary",
            "secondary_style": "LectureSecondary",
            "cue_prefix": "lec",
            "line_width_fraction": 0.86,
            "max_lines": 2,
        },
        inputs={"translations": translations},
        note="Speaker turns and translations come from authored word observations.",
    )
    workflow.reapply_with_brand_change(
        token="caption.secondary_color",
        value="#FFD166",
        component="captions.bilingual",
        instance="bilingual",
        style_name="LectureSecondary",
        inputs={"translations": translations},
        note="Reapply bilingual captions after the STUDIO secondary-color override.",
    )
    workflow.component(
        "captions.terminology",
        "terms",
        selection={},
        params={
            "glossary": {"frame": "A single still image in a sequence"},
            "cue_prefix": "lec-term",
            "max_callouts": 2,
            "emphasize": True,
        },
    )
    workflow.component(
        "captions.word_emphasis",
        "emphasis",
        selection={},
        inputs={"keywords": ["moment"]},
        params={"max_highlights": 2},
    )
    workflow.component(
        "captions.speaker_labels",
        "speakers",
        selection={},
        params={
            "labels": {"Lecturer": "Dr. Ada", "Student": "Student Q"},
            "label_mode": "lead",
            "lead_ms": 1500,
        },
    )
    workflow.component(
        "captions.vertical_safe",
        "safety",
        preset="compact",
        selection={},
        params={
            "style_names": ["LecturePrimary", "LectureSecondary"],
            "side_fraction": 0.06,
            "vertical_fraction": 0.10,
            "vertical_boost": 0.04,
            "scale": 1.0,
        },
        note="Apply orientation-aware safe margins to the bilingual caption styles.",
    )
    margin_override = workflow.manual_style_value("LecturePrimary", "margin", 55)
    safety_update = workflow.component(
        "captions.vertical_safe",
        "safety",
        preset=None,
        params={"vertical_fraction": 0.12},
        action="update",
        note="Update safe margins while retaining the manual LecturePrimary margin.",
    )
    retained_margin = _style_margin(workflow.load(), "LecturePrimary")
    margin_override.update(
        {
            "component": "captions.vertical_safe",
            "instance": "safety",
            "action": "update",
            "update_params": {"vertical_fraction": 0.12},
            "update_revision": safety_update["revision"],
            "report_overrides": safety_update["overrides"],
            "value_after_update": retained_margin,
            "preserved_on_update": retained_margin == 55,
        }
    )
    workflow.manual_override = margin_override
    reset_path = "sequences/main/styles/LecturePrimary/margin"
    safety_reset = workflow.component(
        "captions.vertical_safe",
        "safety",
        preset=None,
        action="reset",
        reset=(reset_path,),
        note="Reset only the manually overridden margin path to the generated safe value.",
    )
    final_margin = _style_margin(workflow.load(), "LecturePrimary")
    workflow.reset_evidence = {
        "component": "captions.vertical_safe",
        "instance": "safety",
        "path": reset_path,
        "action": "reset",
        "revision": safety_reset["revision"],
        "reset_entries": safety_reset["reset"],
        "report_overrides": safety_reset["overrides"],
        "before_reset_value": retained_margin,
        "after_reset_value": final_margin,
        "restored_generated": final_margin != retained_margin,
        "generated_after_update": round(180 * 0.12),
    }
    margin_override.update(
        {
            "value_after_reset": final_margin,
            "preserved": retained_margin == 55,
            "resolved_by_reset": final_margin != retained_margin,
        }
    )
    workflow.component(
        "graphics.opening_title",
        "title",
        selection={"range": {"start": 0, "end": 15}},
        params={
            "title": "Motion & Time",
            "subtitle": "Synthetic bilingual lecture",
            "kicker": "OPENSCISSORS LECTURE",
            "fade_frames": 3,
            "scale_start": 0.98,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.chapter_card",
        "chapter",
        selection={"range": {"start": 15, "end": 30}},
        params={
            "number": "01",
            "title": "Frames and Flow",
            "subtitle": "A bilingual lecture demo",
            "fade_frames": 3,
            "scale_start": 0.97,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.lower_third",
        "lower",
        preset="interview",
        selection={"range": {"start": 30, "end": 45}},
        params={
            "name": "Dr. Ada",
            "role": "Lecturer / OpenScissors",
            "slide_frames": 4,
            "fade_frames": 3,
            "slide_distance": 0.12,
        },
    )
    workflow.fallback_playbook = {
        "missing_observations": (
            "Bilingual captions, duck/leveling and speaker labels request tasks or fall "
            "back to clip spans; lecture still edits safely without a review gate."
        ),
        "missing_translation": (
            "Primary cues remain, secondary cues are omitted and missing_translations is "
            "recorded until inputs.translations is supplied on reapply."
        ),
        "missing_presenter_clip": (
            "multiview.presenter_inset and color.backlit_face require the designated clip; "
            "select the remaining slide or presenter clip explicitly after manual splits."
        ),
        "font_fallback": (
            "Chinese and Latin captions use fontconfig/Pillow glyph coverage; if the host "
            "lacks the preferred family an installed fallback is chosen and recorded in "
            "font_fallbacks metadata."
        ),
        "safe_area_reset": (
            "vertical_safe retains manual margin overrides on update; reset with the exact "
            "style path (or 'all') when a brand safe-area change must win."
        ),
    }
    return workflow.finalize(
        decisions={
            "story": (
                "Bilingual lecture: inset the presenter over the slide, correct synthetic "
                "backlight locally, lightly tone the slide, clean/level the lecturer audio, "
                "caption with translations/glossary/keywords/speaker labels, apply safe "
                "margins and add title/chapter/lower-third graphics."
            ),
            "editorial_choices": (
                "The presenter inset box and luma inputs are synthetic. Translation wording, "
                "glossary definition, labels and title copy are editorial; safe margins are "
                "computed from sequence dimensions and brand tokens."
            ),
            "automation_boundary": (
                "Caption phrase grouping, translation mapping, safe margins, override "
                "retention and reset, brand token reapplication and render frames are "
                "mechanically verified. Real lecture readability and board/slide clarity "
                "need human review."
            ),
        },
        known_limits=[
            "Synthetic slide card and camera chart only; no real classroom readability claim.",
            "Chinese glyph coverage depends on installed fonts; fallback family varies by host.",
            "The brief has one slide clip, not a four-up teaching layout; presenter inset is deliberately a single-clip transform plus border track.",
            "The preview covers the brief's selected lecture range rather than the whole lecture; opening title sits before that range at seconds=4.",
        ],
    )


def _research(workflow: _Workflow) -> dict[str, Any]:
    fps = workflow.fps
    length = workflow.length
    words = _word_observations(
        "research",
        "mic",
        fps,
        length,
        [
            (
                "Moderator",
                [
                    (2, 8, "Baseline"),
                    (8, 11, "is"),
                    (11, 14, "on"),
                    (14, 18, "the"),
                    (18, 23, "left."),
                ],
            ),
            (
                "Moderator",
                [
                    (24, 32, "Treatment"),
                    (32, 35, "is"),
                    (35, 38, "on"),
                    (38, 41, "the"),
                    (41, 48, "right."),
                ],
            ),
            (
                "Researcher",
                [
                    (49, 51, "The"),
                    (51, 55, "delta"),
                    (55, 57, "is"),
                    (57, 60, "synthetic."),
                ],
            ),
        ],
    )
    workflow.record_observations([_analysis_edit("mic", words)])
    workflow.ordinary(
        "Clear placeholder cue before bilingual research captions",
        Captions(sequence="main", cues=()),
    )
    workflow.component(
        "multiview.side_by_side",
        "sbs",
        preset="spaced",
        selection={"roles": {"left": "reference", "right": "treatment"}},
        params={
            "layout": "left-right",
            "gap": 0.03,
            "margin": 0.02,
            "focus_a": [0.5, 0.5],
            "focus_b": [0.5, 0.5],
            "corner_radius": 0.03,
            "shadow": False,
        },
        note="Normalize the existing two feeds into gap-separated cover-cropped panels.",
    )
    workflow.component(
        "multiview.detail_magnifier",
        "detail",
        preset="compact",
        selection={"clips": ["reference"]},
        params={
            "region": [0.15, 0.20, 0.24, 0.18],
            "box": [0.03, 0.06, 0.24, 0.18],
            "aspect_tolerance": 0.02,
            "corner_radius": 0.05,
            "shadow": True,
        },
        note="Overlay a matched-aspect detail window on the reference feed.",
    )
    series_frames = [max(1, length // 12), length // 2, max(2, length - length // 12)]
    workflow.component(
        "multiview.data_overlay",
        "data",
        selection={},
        inputs={
            "series": [
                {"frame": series_frames[0], "value": 0.0},
                {"frame": series_frames[1], "value": 12.5},
                {"frame": series_frames[2], "value": 18.0},
            ]
        },
        params={
            "label": "Synthetic delta",
            "unit": "px",
            "decimals": 1,
            "template": "{label}: {value} {unit}",
            "box": [0.34, 0.04, 0.34, 0.18],
            "font_size": 0.075,
            "hold_frames": 0,
        },
        note="Synthetic measurement series is clearly labelled; it is not study evidence.",
    )
    workflow.component(
        "audio.cleanup",
        "cleanup",
        selection={"tracks": ["A1"]},
        params={
            "highpass_hz": 90,
            "denoise": True,
            "low_eq_db": 0.0,
            "presence_eq_db": 1.0,
            "high_eq_db": 0.0,
        },
    )
    workflow.component(
        "audio.deess",
        "deess",
        selection={"tracks": ["A1"]},
        params={"attenuation_db": 3.0},
    )
    workflow.component(
        "audio.leveling",
        "leveling",
        preset="podcast",
        selection={"roles": {"voice": "A1"}},
        inputs={"levels": _leveling_levels(workflow.load(), "A1")},
        params={
            "target_db": -18.0,
            "min_gain_db": -12.0,
            "max_gain_db": 12.0,
        },
    )
    translations = {
        "Baseline is on the left.": "左侧是基线。",
        "Treatment is on the right.": "右侧是处理组。",
        "The delta is synthetic.": "差值为合成演示。",
    }
    workflow.component(
        "captions.bilingual",
        "bilingual",
        preset="default",
        selection={},
        params={
            "primary_style": "ResearchPrimary",
            "secondary_style": "ResearchSecondary",
            "cue_prefix": "res",
            "line_width_fraction": 0.86,
            "max_lines": 2,
        },
        inputs={"translations": translations},
        note="Neutral bilingual captions preserve condition wording and translations.",
    )
    workflow.reapply_with_brand_change(
        token="caption.secondary_color",
        value="#8FD3FF",
        component="captions.bilingual",
        instance="bilingual",
        style_name="ResearchSecondary",
        inputs={"translations": translations},
        note="Reapply bilingual research captions after the STUDIO secondary-color override.",
    )
    workflow.component(
        "captions.terminology",
        "terms",
        selection={},
        inputs={"glossary": {"delta": "Treatment minus baseline measurement"}},
        params={
            "cue_prefix": "res-term",
            "max_callouts": 2,
            "emphasize": True,
        },
    )
    workflow.component(
        "captions.word_emphasis",
        "emphasis",
        selection={},
        inputs={"keywords": ["Baseline", "Treatment"]},
        params={"max_highlights": 2},
    )
    workflow.component(
        "captions.speaker_labels",
        "speakers",
        selection={},
        params={
            "labels": {"Moderator": "Moderator", "Researcher": "Study author"},
            "label_mode": "lead",
            "lead_ms": 1500,
        },
    )
    workflow.component(
        "graphics.opening_title",
        "title",
        selection={"range": {"start": 0, "end": min(12, length)}},
        params={
            "title": "Reference vs Treatment",
            "subtitle": "Neutral comparison · synthetic example",
            "kicker": "RESEARCH",
            "fade_frames": 2,
            "scale_start": 0.98,
            "scale_end": 1.0,
        },
    )
    workflow.component(
        "graphics.lower_third",
        "lower",
        preset="minimal",
        selection={"range": {"start": length // 4, "end": 3 * length // 4}},
        params={
            "name": "A: Baseline | B: Treatment",
            "role": "Neutral grade · synchronized comparison",
            "slide_frames": 4,
            "fade_frames": 3,
            "slide_distance": 0.1,
        },
    )
    workflow.fallback_playbook = {
        "missing_observations": (
            "Bilingual captions, terminology/emphasis/labels and leveling request tasks or "
            "fallback to available spans; none blocks editing or comparison integrity."
        ),
        "missing_translation": (
            "Primary cues remain and missing_translations is reported; translation review "
            "is deliberately editorial rather than hidden."
        ),
        "missing_source_clip": (
            "side_by_side requires two distinct video clips; detail_magnifier requires one "
            "selected main clip; four_up is not applied because this brief has two sources."
        ),
        "overlay_review": (
            "The magnifier and synthetic delta overlay occupy parts of the frame. On real "
            "study footage move them to a designated callout band so they never obscure "
            "evidence regions; use plain grade-off comparison rendering for publication."
        ),
        "font_fallback": (
            "Neutral captions resolve fonts by host fontconfig; CJK glyph coverage can vary "
            "across machines and is recorded in font_fallbacks metadata."
        ),
    }
    return workflow.finalize(
        decisions={
            "story": (
                "Research comparison: standardize two synchronized feeds into side-by-side "
                "cover-cropped panels, add a matched-aspect detail window and a clearly "
                "labelled synthetic delta overlay, clean/level narration, caption bilingually "
                "with glossary/keyword/speaker helpers and identify conditions with title/"
                "lower-third graphics."
            ),
            "color_policy": (
                "No color.match, grain, halation, soft diffusion or film contrast is applied "
                "to either research feed. Both sources keep their original brief picture "
                "except for the side-by-side layout geometry and detail crop. This neutral "
                "choice avoids grading evidence away; any normalization must be applied "
                "identically and documented before presentation."
            ),
            "editorial_choices": (
                "Condition wording, the synthetic delta values/unit, overlay placement and "
                "copy are illustrative. Real research projects must supply measured data, "
                "reserve a callout area outside evidence, and label any crop/magnifier."
            ),
            "automation_boundary": (
                "Side-by-side crop/box geometry, detail aspect matching, overlay series "
                "timing, captions/styles and render frames are mechanically verified. "
                "Evidence validity, measurement provenance and publication layout are "
                "human editorial/research responsibilities."
            ),
        },
        known_limits=[
            "Synthetic moving charts only; the delta overlay values are illustrative and not evidence.",
            "four_up is not exercised: the brief has two video sources, not four. comparison_wipe is not stacked on side_by_side because both own clip geometry/masks.",
            "The detail magnifier and data overlay occupy frame regions; this 320x180 demo does not claim a publication-safe callout band exists.",
            "No color matching or creative texture is applied; matching in real multi-camera research needs identical transforms and explicit documentation.",
            "CJK font coverage depends on host fonts; the preview is a selected-range software render.",
        ],
    )


_BUILDERS = {
    "interview": _interview,
    "promo": _promo,
    "lecture": _lecture,
    "research": _research,
}


def generate(
    root: Path,
    *,
    seconds: int = 4,
    names: list[str] | None = None,
    overwrite: bool = False,
    render_preview: bool = True,
) -> dict[str, Any]:
    """Build delivered brief workflows and return the deterministic summary."""
    root = Path(root)
    selected = list(names) if names else list(BRIEFS)
    for name in selected:
        if name not in BRIEFS:
            raise ValueError(f"Unknown brief: {name}")
    root.mkdir(parents=True, exist_ok=True)
    import concurrent.futures

    def build(name: str) -> dict[str, Any]:
        workflow = _Workflow(
            root,
            name,
            seconds,
            render_preview=render_preview,
            overwrite=overwrite,
        )
        return _BUILDERS[name](workflow)

    workers = min(len(selected), max(1, os.cpu_count() or 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(build, selected)) if selected else []
    summary_briefs = dict(zip(selected, results, strict=True))
    report = {
        "kind": "synthetic",
        "label": "synthetic",
        "seconds": seconds,
        "briefs": summary_briefs,
    }
    (root / "deliveries.report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf8",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deliver the four synthetic M4 briefs through real component workflows."
    )
    parser.add_argument("root", type=Path, help="Target directory for generated delivery folders.")
    parser.add_argument("--seconds", type=int, default=4, help="Synthetic source duration in seconds.")
    parser.add_argument(
        "--only",
        action="append",
        choices=sorted(BRIEFS),
        help="Deliver only the named brief (repeatable).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing brief folders under the target directory.",
    )
    parser.add_argument(
        "--no-render",
        action="store_true",
        help="Skip preview rendering; projects, reports and selections are still written.",
    )
    args = parser.parse_args(argv)
    report = generate(
        args.root,
        seconds=args.seconds,
        names=args.only,
        overwrite=args.overwrite,
        render_preview=not args.no_render,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
