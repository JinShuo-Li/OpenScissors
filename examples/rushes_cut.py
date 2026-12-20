"""Log rushes, select ranges and assemble an evaluated first cut.

Builds on ``examples/rushes.py``: an unfamiliar editor's deterministic first
cut is assembled from logged rushes with ordinary public OpenScissors APIs and
bundled components (shot matching, an action cut, pause compression, music
ducking, opening title, lower third and a feathered local repair). A separate
reference cut and a scripted acceptable revision are produced from the same
excerpts so the evaluation harness can measure meaning errors, manual
corrections, audio continuity and actual revision time. Human preference votes
are optional; without a vote file they are reported as uncollected.

    python examples/rushes_cut.py demo/rushes-cut --seconds 4
    python examples/rushes_cut.py demo/rushes-cut --no-render --votes votes.json

All media and logs are synthetic and generated under the chosen output folder;
never commit them.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from openscissors import ComponentEdit, Observation
from openscissors.edit import AnalysisEdit, Place, Visual
from openscissors.effects import Mask, Picture
from openscissors.media import probe, render
from openscissors.model import Asset, Clip, Project, Sequence, Track
from openscissors.store import Store
from openscissors.timing import FrameRange

try:
    import rushes
except ImportError:  # pragma: no cover - direct checkout invocation fallback
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import rushes

SELECTION_FORMAT = "openscissors.rushes.selection/1"
EVALUATION_FORMAT = "openscissors.rushes.evaluation/1"
VOTES_FORMAT = "openscissors.rushes_votes/1"
REPORT_FORMAT = "openscissors.rushes_cut/1"

PROVIDER = "rushes-synthetic"
PROVIDER_VERSION = "1"
PROVIDER_SETTINGS = "deterministic-manual"

TITLE_TEXT = {
    "title": "Harbor & Studio",
    "subtitle": "Two voices, one cut",
    "kicker": "SYNTHETIC RUSHES BRIEF",
}
LOWER_THIRD = {"name": "Dr. Ivo Chen", "role": "Visiting Guest"}
HOST_WORDS = ("Welcome to the harbor.", "The tide sets the pace.")
GUEST_WORDS = ("Tell us about the studio.", "Light guides the story.")

WORD_FRACTIONS = ((Fraction(18, 100), Fraction(38, 100)), (Fraction(72, 100), Fraction(92, 100)))

PAUSE_PARAMS = {
    "min_pause_ms": 250,
    "target_pause_ms": 150,
    "handle_ms": 50,
    "fade_ms": 15,
    "compress_speaker_handoffs": False,
}

MATCH_BASE = {
    "sample_frames": 3,
    "match_exposure": True,
    "match_balance": True,
    "match_saturation": True,
    "exposure_strength": 1.0,
    "balance_strength": 1.0,
    "saturation_strength": 1.0,
}

DUCK_DRAFT = {
    "lead_ms": 100,
    "attack_ms": 80,
    "reduction_db": 8.0,
    "hold_ms": 250,
    "release_ms": 600,
}
DUCK_REFERENCE = {
    **DUCK_DRAFT,
    "reduction_db": 11.0,
    "hold_ms": 300,
    "release_ms": 380,
}


def _json_write(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf8",
    )


def plan_geometry(log: dict) -> dict[str, Any]:
    """Compute deterministic shot/voice source ranges from the logged shoot."""
    fps = int(log["fps"])
    media_frames = round(float(log["seconds"]) * fps)
    shot_frames = min(fps, max(6, media_frames // 4))
    total_frames = 4 * shot_frames
    video_in_frames = (media_frames - shot_frames) // 2
    voice_frames = 2 * shot_frames
    action_delta = min(4, max(1, shot_frames // 2))
    search_frames = min(8, max(action_delta + 1, shot_frames // 2 + 2))
    return {
        "fps": fps,
        "media_frames": media_frames,
        "shot_frames": shot_frames,
        "total_frames": total_frames,
        "voice_frames": voice_frames,
        "video_in_frames": video_in_frames,
        "source_out_frames": video_in_frames + shot_frames,
        "voice_source_in_frames": video_in_frames,
        "voice_source_out_frames": video_in_frames + voice_frames,
        "action_delta": action_delta,
        "action_peak_frames": 2 * shot_frames + action_delta,
        "search_frames": search_frames,
        "cut_frames": [shot_frames, 2 * shot_frames, 3 * shot_frames],
    }


def _exclusion_reason(rush: dict) -> tuple[str, str]:
    codes = [issue["code"] for issue in rush["issues"]]
    rejects = [issue for issue in rush["issues"] if issue["severity"] == "reject"]
    if not rejects:
        return "unusable", "; ".join(codes)
    only_cue = all(issue["code"] == "visual_cue_conflict" for issue in rejects)
    reason = "visual_cue_conflict" if only_cue else "technical"
    detail = " | ".join(f"{issue['code']}: {issue['message']}" for issue in rejects)
    return reason, detail


def select_rushes(log: dict) -> dict:
    """Select usable takes and explain every technical, duplicate and cue exclusion."""
    geometry = plan_geometry(log)
    excluded: list[dict] = []
    usable_takes = []
    for rush in log["rushes"]:
        if rush["usable"]:
            if rush["kind"] == "take":
                usable_takes.append(rush)
            continue
        reason, detail = _exclusion_reason(rush)
        excluded.append(
            {
                "id": rush["id"],
                "reason": reason,
                "codes": [issue["code"] for issue in rush["issues"]],
                "detail": detail,
            }
        )
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for rush in usable_takes:
        groups.setdefault((rush["scene"], rush["speaker"], rush["camera"]), []).append(rush)
    accepted_takes: list[dict] = []
    for (scene, speaker, camera), members in sorted(groups.items()):
        ordered = sorted(members, key=lambda item: (item["take"] if item["take"] is not None else 0, item["id"]))
        chosen = ordered[0]
        accepted_takes.append(chosen)
        for other in ordered[1:]:
            excluded.append(
                {
                    "id": other["id"],
                    "reason": "alternate_take",
                    "codes": [],
                    "detail": (
                        f"Duplicate alternate: take {other['take']} of {scene}/{speaker} camera "
                        f"{camera} repeats selected take {chosen['take']} with quality "
                        f"{other['quality_score']} vs {chosen['quality_score']}."
                    ),
                }
            )
    # Prefer camera A for the single-camera cut; keep other angles as unused coverage.
    selected_takes: dict[tuple[str, str], dict] = {}
    for chosen in sorted(accepted_takes, key=lambda item: (item["scene"], item["speaker"], item["camera"])):
        key = (chosen["scene"], chosen["speaker"])
        if key not in selected_takes or chosen["camera"] == "A":
            if key in selected_takes and selected_takes[key]["id"] != chosen["id"]:
                previous = selected_takes[key]
                excluded.append(
                    {
                        "id": previous["id"],
                        "reason": "alternate_angle",
                        "codes": [],
                        "detail": (
                            f"Camera {previous['camera']} coverage not used: camera A take "
                            f"{chosen['take']} selected for the single-camera cut."
                        ),
                    }
                )
            selected_takes[key] = chosen
        else:
            excluded.append(
                {
                    "id": chosen["id"],
                    "reason": "alternate_angle",
                    "codes": [],
                    "detail": (
                        f"Camera {chosen['camera']} coverage not used: camera A take "
                        f"{selected_takes[key]['take']} selected for the single-camera cut."
                    ),
                }
            )
    brolls: dict[str, dict] = {}
    for rush in sorted(log["rushes"], key=lambda item: item["id"]):
        if rush["kind"] != "broll" or not rush["usable"]:
            continue
        if rush["scene"] not in brolls:
            brolls[rush["scene"]] = rush
        else:
            excluded.append(
                {
                    "id": rush["id"],
                    "reason": "duplicate_broll",
                    "codes": [],
                    "detail": f"Additional B-roll for {rush['scene']}; {brolls[rush['scene']]['id']} selected.",
                }
            )
    room_tones: dict[str, dict] = {}
    for rush in sorted(log["rushes"], key=lambda item: item["id"]):
        if rush["kind"] == "room_tone" and rush["usable"] and rush["scene"] not in room_tones:
            room_tones[rush["scene"]] = rush
    music = next(
        (rush for rush in sorted(log["rushes"], key=lambda item: item["id"]) if rush["kind"] == "music" and rush["usable"]),
        None,
    )
    harbor_take = selected_takes.get(("harbor", "host"))
    studio_take = selected_takes.get(("studio", "guest"))
    if harbor_take is None or studio_take is None:
        raise ValueError("Rushes fixture lacks usable harbor/host and studio/guest takes")
    if "harbor" not in brolls or "studio" not in brolls or music is None:
        raise ValueError("Rushes fixture lacks required B-roll or music support")
    chosen = {
        "dialogue_a": harbor_take["id"],
        "dialogue_b": studio_take["id"],
        "broll_a": brolls["harbor"]["id"],
        "broll_b": brolls["studio"]["id"],
        "room_tone_a": room_tones.get("harbor", {}).get("id"),
        "room_tone_b": room_tones.get("studio", {}).get("id"),
        "music": music["id"],
    }
    role_map = {
        "dialogue_a": harbor_take,
        "dialogue_b": studio_take,
        "broll_a": brolls["harbor"],
        "broll_b": brolls["studio"],
        "room_tone_a": room_tones.get("harbor"),
        "room_tone_b": room_tones.get("studio"),
        "music": music,
    }
    selected = []
    for role, rush in role_map.items():
        if rush is None:
            continue
        entry: dict[str, Any] = {
            "role": role,
            "id": rush["id"],
            "kind": rush["kind"],
            "scene": rush["scene"],
            "speaker": rush["speaker"],
            "camera": rush["camera"],
            "take": rush["take"],
            "fingerprint": rush["fingerprint"],
            "quality_score": rush["quality_score"],
            "needs_repair": rush["needs_repair"],
        }
        if role in ("dialogue_a", "dialogue_b"):
            entry["source_range_frames"] = {
                "video_shot": [geometry["video_in_frames"], geometry["source_out_frames"]],
                "voice": [geometry["voice_source_in_frames"], geometry["voice_source_out_frames"]],
            }
        elif role in ("broll_a", "broll_b"):
            entry["source_range_frames"] = {
                "video_shot": [geometry["video_in_frames"], geometry["source_out_frames"]],
            }
        selected.append(entry)
    reason_counts: dict[str, int] = {}
    for item in excluded:
        reason_counts[item["reason"]] = reason_counts.get(item["reason"], 0) + 1
    return {
        "format": SELECTION_FORMAT,
        "brief": "Two-location harbor and studio interview first cut",
        "geometry": geometry,
        "chosen": chosen,
        "selected": selected,
        "excluded": sorted(excluded, key=lambda item: item["id"]),
        "summary": {
            "total": len(log["rushes"]),
            "selected": len(selected),
            "excluded": len(excluded),
            "exclusions_by_reason": dict(sorted(reason_counts.items())),
        },
    }


def _word_observations(geometry: dict, asset: str, speaker: str, words: tuple[str, str], fingerprint: str) -> list[Observation]:
    fps = geometry["fps"]
    voice = Fraction(geometry["voice_frames"], fps)
    start = Fraction(geometry["voice_source_in_frames"], fps)
    rows = []
    for index, (text, (lo, hi)) in enumerate(zip(words, WORD_FRACTIONS, strict=True), start=1):
        rows.append(
            Observation(
                id=f"word-{speaker}-{index:02d}",
                kind="word",
                asset=asset,
                stream="audio",
                start=start + lo * voice,
                end=start + hi * voice,
                text=text,
                speaker=speaker,
                confidence=1.0,
                provider=PROVIDER,
                version=PROVIDER_VERSION,
                settings=PROVIDER_SETTINGS,
                fingerprint=fingerprint,
                manual=True,
            )
        )
    return rows


def _timeline_end(project: Project, track_id: str = "V1") -> int:
    sequence = project.sequence("main")
    for track in sequence.tracks:
        if track.id == track_id:
            return max((clip.span.end for clip in track.clips), default=0)
    return 0


def _find_clip(project: Project, track_id: str, clip_id: str):
    for track in project.sequence("main").tracks:
        if track.id != track_id:
            continue
        for clip in track.clips:
            if clip.id == clip_id:
                return clip
    raise KeyError(f"Unknown clip {clip_id} on {track_id}")


def _first_clip_for_asset(project: Project, track_id: str, asset: str):
    sequence = project.sequence("main")
    for track in sequence.tracks:
        if track.id != track_id:
            continue
        for clip in sorted(track.clips, key=lambda item: item.span.start):
            if clip.asset == asset:
                return clip
    raise KeyError(f"No clip for asset {asset} on {track_id}")


def _component(store: Store, component: str, instance: str, *, selection=None, params=None, inputs=None, action="apply", steps=None) -> dict:
    edit = ComponentEdit(
        component=component,
        instance=instance,
        selection=selection or {},
        params=params or {},
        inputs=inputs or {},
        action=action,
    )
    project, report = store.commit_component(edit)
    record = {
        "component": report.get("component", component),
        "instance": report.get("instance", {}).get("id", instance),
        "action": action,
        "revision": report.get("revision"),
        "changed": report.get("changed", True),
        "params": report.get("params", {}),
        "metadata": report.get("metadata", {}),
        "hint_count": len(report.get("hints", [])),
        "fallback_hints": [
            hint.get("reason")
            for hint in report.get("hints", [])
            if hint.get("fallback")
        ],
        "operations": [operation.get("op") for operation in report.get("operations", [])],
    }
    if steps is not None:
        steps.append(record)
    return record


def _artifact_mask(log: dict, feather: float) -> dict[str, Any]:
    rushes_by_id = {rush["id"]: rush for rush in log["rushes"]}
    artifact = None
    for rush in rushes_by_id.values():
        for issue in rush["issues"]:
            if issue["code"] == "burned_in_label":
                artifact = issue
                break
        if artifact:
            break
    if not artifact:
        raise ValueError("Rushes log has no burned_in_label issue to repair")
    x, y, w, h = artifact["bbox"]
    width, height = log["width"], log["height"]
    padding = max(2, round(min(width, height) * 0.03))
    cx = (x + (w - 1) / 2.0) / width
    cy = (y + (h - 1) / 2.0) / height
    return {
        "bbox": [x, y, w, h],
        "mask": {
            "shape": "rectangle",
            "x": round(cx, 6),
            "y": round(cy, 6),
            "width": round((w + 2 * padding) / width, 6),
            "height": round((h + 2 * padding) / height, 6),
            "feather": feather,
            "invert": False,
            "action": "clip",
        },
    }


def _profile_params(profile: str, log: dict, selection: dict, geometry: dict) -> dict[str, Any]:
    artifact = _artifact_mask(log, 0.06 if profile == "draft" else 0.12)
    if profile == "draft":
        duck = dict(DUCK_DRAFT)
        match = dict(MATCH_BASE)
    elif profile == "reference":
        duck = dict(DUCK_REFERENCE)
        match = {**MATCH_BASE, "saturation_strength": 0.75}
    else:
        raise ValueError(f"Unknown cut profile: {profile}")
    return {
        "duck": duck,
        "match": match,
        "pause": dict(PAUSE_PARAMS),
        "action": {"search_frames": geometry["search_frames"], "min_motion": 0.002},
        "artifact": artifact,
        "profile": profile,
    }


def _title_params_for_ranges(profile: str, project: Project, log: dict, selection: dict) -> dict[str, Any]:
    chosen_a = selection["chosen"]["dialogue_a"]
    chosen_b = selection["chosen"]["dialogue_b"]
    harbor_clip = _first_clip_for_asset(project, "V1", chosen_a)
    studio_clip = _first_clip_for_asset(project, "V1", chosen_b)
    title_len = harbor_clip.span.length
    fade = min(6, max(2, title_len // 5))
    while 2 * fade + 1 > title_len and fade > 0:
        fade -= 1
    if fade < 2:
        fade = 0
    if 2 * fade + 1 > title_len:
        raise ValueError("Harbor shot is too short for an opening title fade")
    scale_start = 0.94 if profile == "draft" else 0.98
    if profile == "reference" and fade >= 3:
        fade = max(2, fade - 2)
    title = {
        "title": TITLE_TEXT["title"],
        "subtitle": TITLE_TEXT["subtitle"],
        "kicker": TITLE_TEXT["kicker"],
        "start_frame": harbor_clip.span.start,
        "duration_frames": title_len,
        "fade_frames": fade,
        "scale_start": scale_start,
        "scale_end": 1.0,
        "ease": "smooth",
    }
    lower_len = studio_clip.span.length
    lower_fade = min(4, max(2, lower_len // 5))
    while 2 * lower_fade + 1 > lower_len and lower_fade > 0:
        lower_fade -= 1
    if lower_fade < 2:
        lower_fade = 0
    if profile == "reference" and lower_fade >= 3:
        lower_fade = max(2, lower_fade - 1)
    lower_slide = min(6, max(1, lower_len // 3))
    if profile == "reference":
        lower_slide = max(1, lower_slide - 1)
    if lower_slide >= lower_len:
        lower_slide = max(0, lower_len - 1)
    lower = {
        "name": LOWER_THIRD["name"],
        "role": LOWER_THIRD["role"],
        "start_frame": studio_clip.span.start,
        "duration_frames": lower_len,
        "slide_frames": lower_slide,
        "fade_frames": lower_fade,
        "slide_distance": 0.18 if profile == "draft" else 0.12,
    }
    return {
        "opening_title": title,
        "lower_third": lower,
        "repair_span": {"start": harbor_clip.span.start, "end": harbor_clip.span.end},
        "studio_span": {"start": studio_clip.span.start, "end": studio_clip.span.end},
        "harbor_span": {"start": harbor_clip.span.start, "end": harbor_clip.span.end},
        "artifact": _profile_params(profile, log, selection, plan_geometry(log))["artifact"],
    }


def _build_profile(root: Path, log: dict, selection: dict, profile: str, project_path: Path) -> dict[str, Any]:
    rushes_folder = root / "rushes"
    geometry = selection["geometry"]
    fps = geometry["fps"]
    chosen = selection["chosen"]
    profile_params = _profile_params(profile, log, selection, geometry)
    steps: list[dict] = []

    media_ids = [
        chosen["dialogue_a"],
        chosen["dialogue_b"],
        chosen["broll_a"],
        chosen["broll_b"],
        chosen["music"],
    ]
    if chosen.get("room_tone_a"):
        media_ids.append(chosen["room_tone_a"])
    if chosen.get("room_tone_b"):
        media_ids.append(chosen["room_tone_b"])
    assets = [
        probe(asset_id, rushes_folder / rushes.RUSH_BY_ID[asset_id]["file"])
        for asset_id in media_ids
    ]
    patch_asset = Asset(
        id="repair_patch_blue",
        kind="solid",
        solid=f"#{rushes.RUSH_BY_ID[chosen['dialogue_a']]['color']:06X}",
    )
    assets.append(patch_asset)

    shot = geometry["shot_frames"]
    source_in = Fraction(geometry["video_in_frames"], fps)
    video_clips = (
        Clip(id="v_harbor_host", asset=chosen["dialogue_a"], span=FrameRange(start=0, end=shot), source_in=source_in),
        Clip(id="v_harbor_broll", asset=chosen["broll_a"], span=FrameRange(start=shot, end=2 * shot), source_in=source_in),
        Clip(id="v_studio_guest", asset=chosen["dialogue_b"], span=FrameRange(start=2 * shot, end=3 * shot), source_in=source_in),
        Clip(id="v_studio_broll", asset=chosen["broll_b"], span=FrameRange(start=3 * shot, end=4 * shot), source_in=source_in),
    )
    audio_clips = (
        Clip(id="a_host", asset=chosen["dialogue_a"], span=FrameRange(start=0, end=2 * shot), source_in=source_in),
        Clip(id="a_guest", asset=chosen["dialogue_b"], span=FrameRange(start=2 * shot, end=4 * shot), source_in=source_in),
    )
    project = Project(
        assets=assets,
        sequences=[
            Sequence(
                id="main",
                fps=fps,
                width=log["width"],
                height=log["height"],
                tracks=(
                    Track(id="V1", kind="video", clips=video_clips),
                    Track(id="V2", kind="video"),
                    Track(id="A1", kind="audio", clips=audio_clips),
                    Track(id="A2", kind="audio"),
                ),
            )
        ],
    )
    if project_path.exists():
        project_path.unlink()
    store = Store(project_path)
    store.create(project)

    # Author deterministic speech observations mapped to source seconds.
    by_id = {rush["id"]: rush for rush in log["rushes"]}
    for asset_id, speaker, words in (
        (chosen["dialogue_a"], "host", HOST_WORDS),
        (chosen["dialogue_b"], "guest", GUEST_WORDS),
    ):
        observations = _word_observations(
            geometry,
            asset_id,
            speaker,
            words,
            by_id[asset_id]["fingerprint"],
        )
        store.commit(
            AnalysisEdit(
                asset=asset_id,
                stream="audio",
                provider=PROVIDER,
                version=PROVIDER_VERSION,
                settings=PROVIDER_SETTINGS,
                observations=tuple(observations),
                replace=True,
            )
        )

    # 1. Shot matching toward the interview take for each B-roll.
    for instance, reference_clip, target_clip in (
        ("match_harbor", "v_harbor_host", "v_harbor_broll"),
        ("match_studio", "v_studio_guest", "v_studio_broll"),
    ):
        _component(
            store,
            "color.match",
            instance,
            selection={"roles": {"reference": reference_clip, "target": target_clip}},
            params=profile_params["match"],
            steps=steps,
        )

    # 2. Action cut: roll the B-roll/guest seam to the annotated action peak.
    _component(
        store,
        "rhythm.action_match",
        "action_cut",
        selection={"tracks": ["V1"]},
        inputs={
            "actions": [
                geometry["cut_frames"][0],
                geometry["action_peak_frames"],
                geometry["cut_frames"][2],
            ]
        },
        params=profile_params["action"],
        steps=steps,
    )

    # 3. Pause compression across linked picture and dialogue.
    _component(
        store,
        "dialogue.pause_compress",
        "pause_compress",
        selection={"tracks": ["V1", "A1"]},
        params=profile_params["pause"],
        steps=steps,
    )

    # 4. Place the music bed across the compressed timeline.
    project = store.load()
    duration = _timeline_end(project, "V1")
    project = store.commit(
        Place(
            track="A2",
            clip=Clip(
                id="music_bed_clip",
                asset=chosen["music"],
                span=FrameRange(start=0, end=duration),
                source_in=Fraction(0),
            ),
        )
    )
    steps.append(
        {
            "component": "edit.place",
            "instance": "music_bed_clip",
            "action": "place",
            "revision": project.revision,
            "changed": True,
            "span": [0, duration],
        }
    )

    # 5. Duck the music under the mapped speech observations.
    _component(
        store,
        "audio.duck",
        "duck",
        selection={"roles": {"voice": "A1", "music": "A2"}},
        params=profile_params["duck"],
        steps=steps,
    )

    # 6. Titles tuned for the current compressed picture ranges.
    project = store.load()
    title_params = _title_params_for_ranges(profile, project, log, selection)
    _component(
        store,
        "graphics.opening_title",
        "opening_title",
        params=title_params["opening_title"],
        steps=steps,
    )
    _component(
        store,
        "graphics.lower_third",
        "lower_third",
        params=title_params["lower_third"],
        steps=steps,
    )

    # 7. Local repair: editable feathered patch over the burned-in label.
    project = store.load()
    repair_span = title_params["repair_span"]
    mask_data = title_params["artifact"]["mask"]
    mask = Mask.model_validate(mask_data)
    repair_clip = Clip(
        id="repair_patch",
        asset="repair_patch_blue",
        span=FrameRange(start=repair_span["start"], end=repair_span["end"]),
        source_in=Fraction(0),
        picture=Picture(mask=mask),
    )
    project = store.commit(Place(track="V2", clip=repair_clip))
    steps.append(
        {
            "component": "edit.place",
            "instance": "repair_patch",
            "action": "place",
            "revision": project.revision,
            "changed": True,
            "span": [repair_span["start"], repair_span["end"]],
            "mask": mask_data,
        }
    )
    project = store.load()
    return {
        "profile": profile,
        "path": project_path,
        "store": store,
        "project": project,
        "steps": steps,
        "geometry": geometry,
        "title_params": title_params,
    }


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        result = {}
        for key in sorted(value):
            path = f"{prefix}/{key}" if prefix else str(key)
            result.update(_flatten(value[key], path))
        return result
    return {prefix: value}


def _component_corrections(draft: Project, reference: Project) -> list[dict]:
    draft_instances = {item.id: item for item in draft.components}
    reference_instances = {item.id: item for item in reference.components}
    corrections = []
    for instance_id in sorted(set(draft_instances) & set(reference_instances)):
        left = _flatten(draft_instances[instance_id].params)
        right = _flatten(reference_instances[instance_id].params)
        for key in sorted(set(left) | set(right)):
            if left.get(key) != right.get(key):
                corrections.append(
                    {
                        "target": f"component:{instance_id}",
                        "component": reference_instances[instance_id].component,
                        "parameter": key,
                        "draft": left.get(key),
                        "reference": right.get(key),
                        "apply": "component_reapply",
                    }
                )
    for instance_id in sorted(set(draft_instances) ^ set(reference_instances)):
        corrections.append(
            {
                "target": f"component:{instance_id}",
                "component": (reference_instances.get(instance_id) or draft_instances[instance_id]).component,
                "parameter": "*",
                "draft": draft_instances.get(instance_id) is not None,
                "reference": reference_instances.get(instance_id) is not None,
                "apply": "component_reapply",
            }
        )
    return corrections


def _repair_mask(project: Project) -> Mask | None:
    for track in project.sequence("main").tracks:
        for clip in track.clips:
            if clip.id == "repair_patch" and clip.picture.mask is not None:
                return clip.picture.mask
    return None


def _repair_corrections(draft: Project, reference: Project) -> list[dict]:
    left = _repair_mask(draft)
    right = _repair_mask(reference)
    if left is None or right is None:
        if (left is None) != (right is None):
            return [
                {
                    "target": "clip:repair_patch",
                    "parameter": "picture.mask",
                    "draft": left is not None,
                    "reference": right is not None,
                    "apply": "ordinary_picture",
                }
            ]
        return []
    lflat = _flatten(left.model_dump(mode="json"), "picture/mask")
    rflat = _flatten(right.model_dump(mode="json"), "picture/mask")
    return [
        {
            "target": "clip:repair_patch",
            "parameter": key,
            "draft": lflat.get(key),
            "reference": rflat.get(key),
            "apply": "ordinary_picture",
        }
        for key in sorted(set(lflat) | set(rflat))
        if lflat.get(key) != rflat.get(key)
    ]


def manual_corrections(draft: Project, reference: Project) -> list[dict]:
    return [*_component_corrections(draft, reference), *_repair_corrections(draft, reference)]


def _speaker_map(log: dict) -> dict[str, str]:
    return {rush["id"]: rush["speaker"] for rush in log["rushes"] if rush.get("speaker")}


def _v1_shots(project: Project) -> list[dict]:
    for track in project.sequence("main").tracks:
        if track.id == "V1":
            return [
                {
                    "id": clip.id,
                    "asset": clip.asset,
                    "start": clip.span.start,
                    "end": clip.span.end,
                    "source_in": str(clip.source_in),
                }
                for clip in sorted(track.clips, key=lambda item: item.span.start)
            ]
    return []


def _a1_clips(project: Project) -> list[Clip]:
    for track in project.sequence("main").tracks:
        if track.id == "A1":
            return sorted(track.clips, key=lambda item: item.span.start)
    return []


def audio_continuity(project: Project, log: dict, rendered_audio: Path | None = None) -> dict:
    fps = project.sequence("main").fps
    shots = _v1_shots(project)
    duration = max((shot["end"] for shot in shots), default=0)
    clips = _a1_clips(project)
    gaps: list[list[int]] = []
    overlaps: list[list[int]] = []
    cursor = 0
    for clip in clips:
        if clip.span.start > cursor:
            gaps.append([cursor, clip.span.start])
        elif clip.span.start < cursor:
            overlaps.append([clip.span.start, min(cursor, clip.span.end)])
        cursor = max(cursor, clip.span.end)
    if cursor < duration:
        gaps.append([cursor, duration])
    sync_rows = []
    max_drift = 0.0
    for track in project.sequence("main").tracks:
        if track.id != "V1":
            continue
        for video_clip in track.clips:
            for audio_clip in clips:
                if audio_clip.asset != video_clip.asset:
                    continue
                start = max(video_clip.span.start, audio_clip.span.start)
                end = min(video_clip.span.end, audio_clip.span.end)
                if start >= end:
                    continue
                drift = 0.0
                for frame in sorted({start, start + (end - start) // 2, end - 1}):
                    diff = video_clip.map_time(frame, fps) - audio_clip.map_time(frame, fps)
                    drift = max(drift, abs(float(diff)) * float(fps))
                max_drift = max(max_drift, drift)
                sync_rows.append(
                    {
                        "video_clip": video_clip.id,
                        "audio_clip": audio_clip.id,
                        "asset": video_clip.asset,
                        "overlap": [start, end],
                        "max_drift_frames": round(drift, 6),
                    }
                )
    rendered = None
    if rendered_audio is not None and rendered_audio.is_file():
        import numpy as np

        raw = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(rendered_audio),
                "-vn",
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                str(project.sequence("main").sample_rate),
                "-",
            ]
        )
        samples = np.frombuffer(raw, dtype=np.float32)
        if samples.size:
            window = int(project.sequence("main").sample_rate * 0.1)
            usable = samples[: (samples.size // window) * window]
            windows = usable.reshape(-1, window)
            rms_windows = np.sqrt(np.mean(np.square(windows.astype(np.float64)), axis=1))
            rendered = {
                "rms": round(float(np.sqrt(np.mean(np.square(samples.astype(np.float64))))), 6),
                "min_window_rms": round(float(rms_windows.min()), 6),
                "silent_windows": int(np.sum(rms_windows < 0.005)),
                "window_seconds": 0.1,
                "sample_count": int(samples.size),
            }
    return {
        "track": "A1",
        "timeline_frames": duration,
        "clips": [
            {
                "id": clip.id,
                "asset": clip.asset,
                "span": [clip.span.start, clip.span.end],
                "source_in": str(clip.source_in),
            }
            for clip in clips
        ],
        "gaps": gaps,
        "overlaps": overlaps,
        "covered": not gaps and not overlaps,
        "sync": {
            "pairs": sync_rows,
            "max_drift_frames": round(max_drift, 6),
            "in_sync": max_drift <= 1e-6,
        },
        "rendered_audio": rendered,
    }


def _graphics_text(project: Project, instance_id: str) -> dict[str, Any]:
    for instance in project.components:
        if instance.id == instance_id:
            return dict(instance.params)
    return {}


def meaning_errors(draft: Project, reference: Project, log: dict) -> list[dict]:
    errors: list[dict] = []
    speakers = _speaker_map(log)
    draft_shots = _v1_shots(draft)
    reference_shots = _v1_shots(reference)
    if len(draft_shots) != len(reference_shots):
        errors.append(
            {
                "kind": "shot_count",
                "detail": f"First cut has {len(draft_shots)} shots; reference has {len(reference_shots)}.",
            }
        )
    for index, (left, right) in enumerate(zip(draft_shots, reference_shots, strict=False)):
        if left["asset"] != right["asset"]:
            errors.append(
                {
                    "kind": "shot_asset",
                    "shot": index,
                    "detail": f"Shot {index} uses {left['asset']}; reference uses {right['asset']}.",
                }
            )
    def coverage(project: Project, shots: list[dict]) -> list[str | None]:
        clips = _a1_clips(project)
        rows = []
        for shot in shots:
            midpoint = shot["start"] + max(0, (shot["end"] - shot["start"]) // 2)
            found = None
            for clip in clips:
                if clip.span.start <= midpoint < clip.span.end:
                    found = speakers.get(clip.asset)
                    break
            rows.append(found)
        return rows

    draft_speakers = coverage(draft, draft_shots)
    reference_speakers = coverage(reference, reference_shots)
    for index, (left, right) in enumerate(zip(draft_speakers, reference_speakers, strict=False)):
        if left != right:
            errors.append(
                {
                    "kind": "speaker_coverage",
                    "shot": index,
                    "detail": f"Shot {index} carries speaker {left!r}; reference carries {right!r}.",
                }
            )
    for instance_id, expected in (
        ("opening_title", TITLE_TEXT),
        ("lower_third", LOWER_THIRD),
    ):
        draft_params = _graphics_text(draft, instance_id)
        reference_params = _graphics_text(reference, instance_id)
        for key, value in expected.items():
            if draft_params.get(key) != reference_params.get(key):
                errors.append(
                    {
                        "kind": f"{instance_id}_text",
                        "field": key,
                        "detail": (
                            f"{instance_id} {key} is {draft_params.get(key)!r}; "
                            f"reference is {reference_params.get(key)!r}."
                        ),
                    }
                )
            elif reference_params.get(key) != value and instance_id in {i.id for i in draft.components}:
                errors.append(
                    {
                        "kind": f"{instance_id}_brief",
                        "field": key,
                        "detail": f"Reference {instance_id} {key} does not match the brief text {value!r}.",
                    }
                )
    repair = _repair_mask(draft)
    if repair is None:
        errors.append({"kind": "repair_missing", "detail": "No local repair patch layer found."})
    elif draft_shots:
        v2 = next((track for track in draft.sequence("main").tracks if track.id == "V2"), None)
        patch = next((clip for clip in (v2.clips if v2 else ()) if clip.id == "repair_patch"), None)
        if patch is None or patch.span.start > draft_shots[0]["start"] or patch.span.end < draft_shots[0]["end"]:
            errors.append(
                {
                    "kind": "repair_coverage",
                    "detail": "Repair patch does not cover the full harbor take span.",
                }
            )
    return errors


def _graphics_checks(project: Project) -> dict[str, Any]:
    checks = {}
    for instance in project.components:
        if instance.component not in ("graphics.opening_title", "graphics.lower_third"):
            continue
        metadata = instance.metadata or {}
        fade = metadata.get("fade_frames")
        span = metadata.get("span")
        span_length = (span["end"] - span["start"]) if span else None
        checks[instance.id] = {
            "component": instance.component,
            "text": {
                key: instance.params.get(key)
                for key in ("title", "subtitle", "kicker", "name", "role")
                if key in instance.params
            },
            "span": span,
            "fade_frames": fade,
            "key_count": metadata.get("key_count"),
            "line_count": metadata.get("line_count"),
            "fallback": metadata.get("fallback", False),
            "font_file": metadata.get("font_file"),
            "fade_fits_span": (
                span_length is not None and fade is not None and 2 * fade + 1 <= span_length
            ),
        }
    return checks


def load_votes(path: Path | str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf8"))
    if data.get("format") != VOTES_FORMAT:
        raise ValueError("Unsupported vote file format; expected openscissors.rushes_votes/1")
    votes = data.get("votes")
    if not isinstance(votes, list):
        raise ValueError("Vote file must contain a votes list")
    counts = {"first_cut": 0, "reference": 0, "tie": 0, "reject_both": 0}
    scopes: dict[str, dict[str, int]] = {}
    for index, vote in enumerate(votes):
        if not isinstance(vote, dict):
            raise ValueError(f"Vote {index} must be an object")
        preference = vote.get("preference")
        if preference not in counts:
            raise ValueError(f"Vote {index} has invalid preference: {preference!r}")
        if not vote.get("evaluator"):
            raise ValueError(f"Vote {index} requires an evaluator")
        counts[preference] += 1
        scope = str(vote.get("scope") or "cut")
        bucket = scopes.setdefault(scope, {"first_cut": 0, "reference": 0, "tie": 0, "reject_both": 0})
        bucket[preference] += 1
    return {
        "status": "collected",
        "source": str(path),
        "format": VOTES_FORMAT,
        "count": len(votes),
        "counts": counts,
        "by_scope": scopes,
        "votes": votes,
    }


def _vote_template() -> dict:
    return {
        "format": VOTES_FORMAT,
        "note": "Optional human evaluation input. Keep private votes out of Git.",
        "votes": [
            {
                "evaluator": "",
                "timestamp": "",
                "scope": "cut",
                "preference": "first_cut|reference|tie|reject_both",
                "reason": "",
            }
        ],
    }


def _render_checks(project: Project, rendered_path: Path, log: dict) -> dict[str, Any]:
    import av
    import numpy as np

    artifact_bbox = None
    for rush in log["rushes"]:
        for issue in rush["issues"]:
            if issue["code"] == "burned_in_label":
                artifact_bbox = issue["bbox"]
                break
        if artifact_bbox:
            break
    magenta_total = 0
    with av.open(str(rendered_path)) as container:
        for index, frame in enumerate(container.decode(video=0)):
            if index % 6 != 0:
                continue
            image = frame.to_ndarray(format="rgb24")
            if artifact_bbox:
                x, y, w, h = artifact_bbox
                patch = image[y : y + h, x : x + w].astype(np.int16)
                red, green, blue = patch[..., 0], patch[..., 1], patch[..., 2]
                magenta = (red > 150) & (blue > 150) & (green < 100)
                magenta_total += int(magenta.sum())
    return {
        "file": rendered_path.name,
        "artifact_bbox": artifact_bbox,
        "magenta_pixels_in_artifact_region": magenta_total,
        "artifact_visible": magenta_total > 0,
    }


def _render_media(project: Project, root: Path, output: Path) -> dict[str, Any]:
    plan = render(project, "main", output, root=root, preview=False, overwrite=True)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(f"Render produced no file: {output}")
    return {
        "file": output.name,
        "frames": plan.window.length if plan.window else plan.project.sequence("main").duration_frames,
        "bytes": output.stat().st_size,
    }


def apply_corrections(
    draft_path: Path,
    revision_path: Path,
    corrections: list[dict],
    reference: Project,
) -> dict[str, Any]:
    """Apply manual corrections to an editable copy of the first cut and time it."""
    shutil.copyfile(draft_path, revision_path)
    store = Store(revision_path)
    started = time.perf_counter()
    applied: list[dict] = []
    reference_instances = {item.id: item for item in reference.components}
    by_target: dict[str, list[dict]] = {}
    for correction in corrections:
        by_target.setdefault(correction["target"], []).append(correction)
    for target in sorted(by_target):
        rows = by_target[target]
        if target.startswith("component:"):
            instance_id = target.split(":", 1)[1]
            reference_instance = reference_instances.get(instance_id)
            if reference_instance is None:
                raise ValueError(f"Reference has no component instance {instance_id}")
            edit = ComponentEdit(
                component=reference_instance.component,
                instance=instance_id,
                params=dict(reference_instance.params),
                action="reapply",
            )
            project, report = store.commit_component(edit)
            applied.append(
                {
                    "target": target,
                    "apply": "component_reapply",
                    "revision": report.get("revision"),
                    "changed": report.get("changed"),
                    "parameters": [row["parameter"] for row in rows],
                }
            )
        elif target == "clip:repair_patch":
            project = store.load()
            for track in project.sequence("main").tracks:
                if track.id != "V2":
                    continue
                for clip in track.clips:
                    if clip.id != "repair_patch":
                        continue
                    reference_mask = _repair_mask(reference)
                    if reference_mask is None:
                        raise ValueError("Reference repair mask missing")
                    updated = clip.picture.model_copy(update={"mask": reference_mask})
                    project = store.commit(
                        Visual(
                            sequence="main",
                            track="V2",
                            clip_id="repair_patch",
                            settings=updated,
                        )
                    )
                    applied.append(
                        {
                            "target": target,
                            "apply": "ordinary_picture",
                            "revision": project.revision,
                            "changed": True,
                            "parameters": [row["parameter"] for row in rows],
                        }
                    )
                    break
        else:
            raise ValueError(f"Unsupported correction target: {target}")
    elapsed = time.perf_counter() - started
    return {
        "path": revision_path,
        "elapsed_seconds": round(elapsed, 6),
        "applied": applied,
        "project": store.load(),
    }


def evaluate_cut(
    project: Project,
    reference: Project,
    log: dict,
    *,
    votes: dict | None = None,
    rendered: Path | None = None,
    rendered_path: Path | None = None,
) -> dict[str, Any]:
    corrections = manual_corrections(project, reference)
    errors = meaning_errors(project, reference, log)
    continuity = audio_continuity(project, log, rendered_audio=rendered)
    title_checks = _graphics_checks(project)
    repair_mask = _repair_mask(project)
    fps = project.sequence("main").fps
    result: dict[str, Any] = {
        "format": EVALUATION_FORMAT,
        "label": "synthetic",
        "fps": int(fps) if fps.denominator == 1 else float(fps),
        "duration_frames": _timeline_end(project, "V1"),
        "shots": _v1_shots(project),
        "meaning_errors": errors,
        "manual_corrections": corrections,
        "manual_correction_count": len(corrections),
        "audio_continuity": continuity,
        "titles": title_checks,
        "repair": (
            {
                "present": True,
                "mask": repair_mask.model_dump(mode="json") if repair_mask else None,
            }
            if repair_mask
            else {"present": False}
        ),
        "render_check": (
            _render_checks(project, rendered_path, log) if rendered_path and rendered_path.is_file() else None
        ),
        "preference": (
            votes
            if votes is not None
            else {
                "status": "uncollected",
                "format": VOTES_FORMAT,
                "reason": (
                    "No human preference votes were supplied. Deterministic reference-based "
                    "metrics are reported above; collect votes in the documented format to add "
                    "human preferences including ties and reject-both."
                ),
            }
        ),
    }
    result["acceptable"] = (
        not errors
        and not corrections
        and continuity["covered"]
        and continuity["sync"]["in_sync"]
        and repair_mask is not None
    )
    return result


def generate(
    root: Path | str,
    *,
    seconds: float = 4.0,
    overwrite: bool = False,
    render_preview: bool = False,
    votes_path: Path | str | None = None,
) -> dict[str, Any]:
    """Generate the shoot, first cut, reference cut, revision and evaluation."""
    if seconds < 1.5:
        raise ValueError("seconds must be at least 1.5 for usable shot and title ranges")
    root = Path(root)
    if root.exists():
        if not overwrite:
            raise FileExistsError(f"Output folder already exists: {root}")
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}
    started = time.perf_counter()
    rushes_folder = root / "rushes"
    log = rushes.generate(rushes_folder, seconds=seconds, overwrite=True)
    timings["generate_and_log_rushes_seconds"] = round(time.perf_counter() - started, 6)

    started = time.perf_counter()
    selection = select_rushes(log)
    _json_write(root / "selection.json", selection)
    timings["selection_seconds"] = round(time.perf_counter() - started, 6)

    started = time.perf_counter()
    draft = _build_profile(root, log, selection, "draft", root / "first_cut.osc.json")
    timings["first_cut_build_seconds"] = round(time.perf_counter() - started, 6)

    started = time.perf_counter()
    reference = _build_profile(root, log, selection, "reference", root / "reference_cut.osc.json")
    timings["reference_cut_build_seconds"] = round(time.perf_counter() - started, 6)

    votes = load_votes(votes_path) if votes_path else None
    _json_write(root / "votes_template.json", _vote_template())

    draft_rendered = None
    revision_rendered = None
    render_info: dict[str, Any] = {}
    if render_preview:
        started = time.perf_counter()
        render_info["first_cut"] = _render_media(draft["project"], root, root / "first_cut.mp4")
        draft_rendered = root / "first_cut.mp4"
        render_info["reference_cut"] = _render_media(reference["project"], root, root / "reference_cut.mp4")
        timings["first_cut_render_seconds"] = round(time.perf_counter() - started, 6)

    draft_eval = evaluate_cut(
        draft["project"],
        reference["project"],
        log,
        votes=votes,
        rendered=draft_rendered,
        rendered_path=draft_rendered,
    )
    draft_eval["timings_snapshot"] = dict(timings)
    _json_write(root / "evaluation.json", draft_eval)

    started = time.perf_counter()
    revision = apply_corrections(
        root / "first_cut.osc.json",
        root / "revised.osc.json",
        draft_eval["manual_corrections"],
        reference["project"],
    )
    timings["scripted_revision_seconds"] = revision["elapsed_seconds"]
    timings["acceptable_revision_wall_seconds"] = round(
        timings["generate_and_log_rushes_seconds"]
        + timings["selection_seconds"]
        + timings["first_cut_build_seconds"]
        + revision["elapsed_seconds"],
        6,
    )
    if render_preview:
        started = time.perf_counter()
        render_info["revised"] = _render_media(revision["project"], root, root / "revised.mp4")
        revision_rendered = root / "revised.mp4"
        timings["revised_render_seconds"] = round(time.perf_counter() - started, 6)

    revised_eval = evaluate_cut(
        revision["project"],
        reference["project"],
        log,
        votes=votes,
        rendered=revision_rendered,
        rendered_path=revision_rendered,
    )
    revised_eval["revision"] = {
        "elapsed_seconds": revision["elapsed_seconds"],
        "applied": revision["applied"],
        "measurement": "synthetic_scripted_revision",
        "note": (
            "Wall-clock of applying the reference corrections to an editable copy of the "
            "first cut on this machine; not a human or unfamiliar-agent timing."
        ),
    }
    _json_write(root / "revision.json", revised_eval)

    summary = {
        "format": REPORT_FORMAT,
        "label": "synthetic",
        "seconds": seconds,
        "geometry": selection["geometry"],
        "selection": selection["summary"],
        "rushes": log["summary"],
        "first_cut": {
            "revision": draft["project"].revision,
            "steps": draft["steps"],
            "evaluation": {
                "acceptable": draft_eval["acceptable"],
                "meaning_error_count": len(draft_eval["meaning_errors"]),
                "manual_correction_count": draft_eval["manual_correction_count"],
                "audio_covered": draft_eval["audio_continuity"]["covered"],
                "sync_drift_frames": draft_eval["audio_continuity"]["sync"]["max_drift_frames"],
                "gaps": draft_eval["audio_continuity"]["gaps"],
                "titles": draft_eval["titles"],
                "repair": draft_eval["repair"],
                "render_check": draft_eval["render_check"],
                "preference": draft_eval["preference"],
            },
        },
        "reference_cut": {
            "revision": reference["project"].revision,
            "steps": reference["steps"],
        },
        "revised_cut": {
            "revision": revision["project"].revision,
            "acceptable": revised_eval["acceptable"],
            "meaning_error_count": len(revised_eval["meaning_errors"]),
            "manual_correction_count": revised_eval["manual_correction_count"],
            "audio_covered": revised_eval["audio_continuity"]["covered"],
            "sync_drift_frames": revised_eval["audio_continuity"]["sync"]["max_drift_frames"],
            "elapsed_seconds": revision["elapsed_seconds"],
            "applied": revision["applied"],
            "render_check": revised_eval["render_check"],
        },
        "timings": timings,
        "timing_basis": "synthetic_scripted_harness",
        "render": render_info,
        "files": [
            "rushes/rushes.json",
            "selection.json",
            "first_cut.osc.json",
            "reference_cut.osc.json",
            "revised.osc.json",
            "evaluation.json",
            "revision.json",
            "votes_template.json",
            "report.json",
        ],
    }
    _json_write(root / "report.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="Output folder for the cut and evaluation")
    parser.add_argument("--seconds", type=float, default=4.0)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--render", dest="render", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--votes", type=Path, help="Optional openscissors.rushes_votes/1 JSON file")
    args = parser.parse_args(argv)
    report = generate(
        args.folder,
        seconds=args.seconds,
        overwrite=args.overwrite,
        render_preview=args.render,
        votes_path=args.votes,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
