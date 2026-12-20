"""Run a reproducible tuning calibration on synthetic interview material.

Four synthetic interview cases cover two shoots (harbor, studio) and two
speakers (host, guest). Each case snapshots a project with a continuous music
bed, explicit speech regions, a baseline default ducking request, and a manual
reference branch whose gain keys come from a curated envelope. The workbench
sweeps the old default, a candidate grid and the manual reference, renders
blind comparisons, records decisions from two documented deterministic review
policies, reports grouped counts and uncertainty, and promotes the winning
candidate through the real ``promote_preset`` path with failure evidence and
rollback history.

Human preference and human correction times are uncollected; every decision
records ``correction_seconds=None`` and a deterministic policy reason. Treat
the result as tooling evidence on synthetic material, not aesthetic proof.

    python examples/tune_calibration.py demo/tune-calibration
    python examples/tune_calibration.py demo/tune-calibration --quick
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

from openscissors import ComponentEdit
from openscissors.components import Registry, plan_component
from openscissors.edit import Mixdown
from openscissors.media import probe
from openscissors.model import Clip, Project, Sequence, Track
from openscissors.sound import gain_db_at
from openscissors.store import Store
from openscissors.timing import FrameRange
from openscissors.tune import (
    compare_case,
    create_case,
    promote_preset,
    record_decision,
    report_cases,
    sweep_case,
)

CALIBRATION_FORMAT = "openscissors.tune.calibration/1"
MATERIAL = "synthetic-interview"
SECONDS = 3.0
FPS = 24
WIDTH = 64
HEIGHT = 48
SAMPLE_RATE = 48000
SWEEP_ID = "grid-v1"
PRESET_NAME = "interview"

DEFAULT_PARAMS = {
    "lead_ms": 100,
    "attack_ms": 80,
    "reduction_db": 8.0,
    "hold_ms": 250,
    "release_ms": 600,
}
MANUAL_PARAMS = {
    "lead_ms": 100,
    "attack_ms": 80,
    "reduction_db": 10.5,
    "hold_ms": 300,
    "release_ms": 400,
}
GRID = {
    "reduction_db": [8.0, 10.5, 11.0],
    "hold_ms": [300],
    "release_ms": [400],
}

POLICIES: dict[str, dict[str, Any]] = {
    "creator-clarity": {
        "target_depth_db": 11.0,
        "recovery_ms": 800,
        "recovery_weight": 1.0,
        "tie_tolerance": 0.25,
        "min_depth_db": 6.0,
        "max_recovery_penalty_db": 4.0,
        "description": "Prefers close-to-11 dB speech attenuation with recovery within 800 ms.",
    },
    "creator-restraint": {
        "target_depth_db": 8.0,
        "recovery_ms": 650,
        "recovery_weight": 2.0,
        "tie_tolerance": 0.25,
        "min_depth_db": 6.0,
        "max_recovery_penalty_db": 4.0,
        "description": "Prefers 8 dB attenuation with recovery within 650 ms and penalizes lingering beds.",
    },
}

CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "harbor-host",
        "shoot": "harbor",
        "speaker": "host",
        "color": "0x1E64C8",
        "voice_hz": 330,
        "music_hz": 220,
        "speech": [["1/4", "13/20"], ["7/4", "43/20"]],
    },
    {
        "id": "harbor-guest",
        "shoot": "harbor",
        "speaker": "guest",
        "color": "0x1E64C8",
        "voice_hz": 392,
        "music_hz": 220,
        "speech": [["3/10", "7/10"], ["9/5", "17/8"]],
    },
    {
        "id": "studio-host",
        "shoot": "studio",
        "speaker": "host",
        "color": "0x1E8C46",
        "voice_hz": 349,
        "music_hz": 196,
        "speech": [["1/3", "2/3"], ["5/3", "2"]],
    },
    {
        "id": "studio-guest",
        "shoot": "studio",
        "speaker": "guest",
        "color": "0x1E8C46",
        "voice_hz": 415,
        "music_hz": 196,
        "speech": [["2/5", "7/10"], ["9/5", "41/20"]],
    },
)


def _ffmpeg(*args: Any) -> None:
    subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-n", *map(str, args)])


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf8",
    )


def _make_media(folder: Path, definition: dict) -> dict[str, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    cam = folder / "cam.mkv"
    voice = folder / "voice.wav"
    music = folder / "music.wav"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color=c={definition['color']}:s={WIDTH}x{HEIGHT}:r={FPS}:d={SECONDS}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        cam,
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={definition['voice_hz']}:sample_rate={SAMPLE_RATE}:duration={SECONDS}",
        "-fflags",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-c:a",
        "pcm_s16le",
        voice,
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={definition['music_hz']}:sample_rate={SAMPLE_RATE}:duration={SECONDS},volume=0.15",
        "-fflags",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-c:a",
        "pcm_s16le",
        music,
    )
    return {"cam": cam, "voice": voice, "music": music}


def _base_project(definition: dict, media: dict[str, Path]) -> Project:
    frames = round(SECONDS * FPS)
    assets = [
        probe("cam", media["cam"]),
        probe("voice", media["voice"]),
        probe("music", media["music"]),
    ]
    return Project(
        assets=assets,
        sequences=[
            Sequence(
                id="main",
                fps=FPS,
                width=WIDTH,
                height=HEIGHT,
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(
                                id="shot",
                                asset="cam",
                                span=FrameRange(start=0, end=frames),
                            ),
                        ),
                    ),
                    Track(
                        id="voice",
                        kind="audio",
                        clips=(
                            Clip(
                                id="voice-clip",
                                asset="voice",
                                span=FrameRange(start=0, end=frames),
                            ),
                        ),
                    ),
                    Track(
                        id="music",
                        kind="audio",
                        clips=(
                            Clip(
                                id="music-clip",
                                asset="music",
                                span=FrameRange(start=0, end=frames),
                            ),
                        ),
                    ),
                ),
            )
        ],
    )


def _build_case(workspace: Path, cases_dir: Path, definition: dict) -> dict:
    media = _make_media(workspace / "media" / definition["id"], definition)
    project = _base_project(definition, media)
    store = Store(workspace / f"{definition['id']}.osc.json")
    if store.path.exists():
        store.path.unlink()
    store.create(project)
    speech_seconds = tuple((str(lo), str(hi)) for lo, hi in definition["speech"])
    manual_edit = ComponentEdit(
        component="audio.duck",
        instance="manual-reference",
        selection={"roles": {"voice": "voice", "music": "music"}},
        params=MANUAL_PARAMS,
        speech_seconds=speech_seconds,
    )
    manual_project = plan_component(project, workspace, manual_edit).project
    manual_track = next(
        track for track in manual_project.sequence("main").tracks if track.id == "music"
    )
    store.create_branch("manual")
    store.branch_commit(
        "manual",
        Mixdown(sequence="main", track="music", settings=manual_track.mix),
    )
    case = create_case(
        store,
        definition["id"],
        "audio.duck",
        selection={"roles": {"voice": "voice", "music": "music"}},
        params=DEFAULT_PARAMS,
        speech_seconds=speech_seconds,
        intent=(
            f"Ducking calibration for synthetic {definition['shoot']} interview "
            f"with the {definition['speaker']} speaker and a continuous music bed"
        ),
        material=MATERIAL,
        source_session=definition["shoot"],
        speaker=definition["speaker"],
        editor="unassigned",
        reference=None,
        manual="branch:manual",
        cases_dir=cases_dir,
    )
    return {"definition": definition, "case": case, "store": store}


def _speech_fractions(definition: dict) -> list[tuple[Fraction, Fraction]]:
    return [(Fraction(lo), Fraction(hi)) for lo, hi in definition["speech"]]


def _music_mix(project: Project):
    return next(
        track.mix for track in project.sequence("main").tracks if track.id == "music"
    )


def envelope_metrics(project: Project, speech: list[tuple[Fraction, Fraction]], recovery_ms: int) -> dict[str, Any]:
    """Measure the music gain envelope at speech points and after recovery."""
    mix = _music_mix(project)
    keys = mix.gain_keys
    depth_points = []
    recovery_points = []
    for lo, hi in speech:
        length = hi - lo
        for moment in (lo, lo + length / 2, hi - Fraction(1, 100)):
            sample = round(moment * SAMPLE_RATE)
            depth_points.append(gain_db_at(keys, sample, SAMPLE_RATE))
        recovery_at = hi + Fraction(recovery_ms, 1000)
        recovery_points.append(
            gain_db_at(keys, round(recovery_at * SAMPLE_RATE), SAMPLE_RATE)
        )
    depth_db = max(0.0, -min(depth_points)) if depth_points else 0.0
    penalty_db = max((max(0.0, -value) for value in recovery_points), default=0.0)
    return {
        "depth_db": round(depth_db, 6),
        "recovery_penalty_db": round(penalty_db, 6),
        "recovery_window_ms": recovery_ms,
        "gain_key_count": len(keys),
    }


def _policy_score(policy: dict, metrics: dict) -> float:
    return abs(metrics["depth_db"] - policy["target_depth_db"]) + policy[
        "recovery_weight"
    ] * metrics["recovery_penalty_db"]


def _policy_rejected(policy: dict, metrics: dict) -> bool:
    return (
        metrics["depth_db"] < policy["min_depth_db"]
        or metrics["recovery_penalty_db"] > policy["max_recovery_penalty_db"]
    )


def policy_choice(
    policy_name: str,
    a_name: str,
    a_metrics: dict,
    b_name: str,
    b_metrics: dict,
) -> tuple[str, dict[str, Any]]:
    policy = POLICIES[policy_name]
    a_score = _policy_score(policy, a_metrics)
    b_score = _policy_score(policy, b_metrics)
    a_rejected = _policy_rejected(policy, a_metrics)
    b_rejected = _policy_rejected(policy, b_metrics)
    if a_rejected and b_rejected:
        choice = "reject_both"
    elif a_rejected:
        choice = "b"
    elif b_rejected:
        choice = "a"
    elif abs(a_score - b_score) <= policy["tie_tolerance"]:
        choice = "tie"
    else:
        choice = "a" if a_score < b_score else "b"
    details = {
        "policy": policy_name,
        "policy_description": policy["description"],
        "policy_kind": "deterministic_proxy_not_human_preference",
        "a": {"name": a_name, "metrics": a_metrics, "score": round(a_score, 6), "rejected": a_rejected},
        "b": {"name": b_name, "metrics": b_metrics, "score": round(b_score, 6), "rejected": b_rejected},
        "choice": choice,
        "tie_tolerance": policy["tie_tolerance"],
    }
    return choice, details


def _variant_projects(case_dir: Path, sweep: dict) -> dict[str, Project]:
    sweep_dir = case_dir / "sweeps" / sweep["id"]
    projects = {}
    for variant in sweep["variants"]:
        projects[variant["name"]] = Store(sweep_dir / variant["project_file"]).load()
    return projects


def run_calibration(root: Path | str, *, quick: bool = False) -> dict[str, Any]:
    """Execute the calibration workflow on synthetic material and return its report."""
    root = Path(root)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / "workspace"
    cases_dir = root / "cases"
    comparisons_dir = root / "comparisons"
    workspace.mkdir(parents=True, exist_ok=True)
    comparisons_dir.mkdir(parents=True, exist_ok=True)
    definitions = [CASES[0]] if quick else list(CASES)
    for definition in definitions:
        _build_case(workspace, cases_dir, definition)

    case_results: list[dict[str, Any]] = []
    recorded_decisions: list[dict[str, Any]] = []
    for case_index, definition in enumerate(definitions):
        case_id = definition["id"]
        speech = _speech_fractions(definition)
        sweep = sweep_case(
            cases_dir,
            case_id,
            SWEEP_ID,
            grid=GRID,
            context_seconds=0.25,
            render_previews=True,
        )
        case_dir = cases_dir / case_id
        projects = _variant_projects(case_dir, sweep)
        variants = {variant["name"]: variant for variant in sweep["variants"]}
        metrics_by_policy: dict[str, dict[str, dict]] = {}
        for policy_name, policy in POLICIES.items():
            metrics_by_policy[policy_name] = {
                name: envelope_metrics(project, speech, policy["recovery_ms"])
                for name, project in projects.items()
            }
        candidates = sorted(
            name for name, variant in variants.items() if variant["kind"] == "candidate"
        )
        if not candidates:
            raise RuntimeError("Sweep produced no candidates")
        best_by_policy = {}
        for policy_name, policy in POLICIES.items():
            best_by_policy[policy_name] = min(
                candidates,
                key=lambda name: (
                    _policy_score(policy, metrics_by_policy[policy_name][name]),
                    name,
                ),
            )
        manual_match = next(
            (
                name
                for name in candidates
                if all(
                    abs(float(variants[name]["params"].get(key, 0)) - float(value)) < 1e-9
                    for key, value in MANUAL_PARAMS.items()
                )
            ),
            None,
        )
        if manual_match is None:
            raise RuntimeError("Candidate grid did not include the manual reference parameters")
        clarity_best = best_by_policy["creator-clarity"]
        restraint_best = best_by_policy["creator-restraint"]
        comparison_specs = [
            ("default-vs-clarity", "default", clarity_best, f"seed-{case_id}-default", ["creator-clarity", "creator-restraint"]),
            ("restraint-vs-clarity", restraint_best, clarity_best, f"seed-{case_id}-disagreement", ["creator-clarity", "creator-restraint"]),
            ("manual-match-vs-manual", manual_match, "manual", f"seed-{case_id}-manual", ["creator-clarity", "creator-restraint"]),
        ]
        case_comparisons: list[dict[str, Any]] = []
        for label, a_name, b_name, seed_text, editors in comparison_specs:
            if a_name == b_name:
                continue
            seed = sum(ord(char) for char in seed_text) + case_index
            output = comparisons_dir / case_id / f"{label}.html"
            output.parent.mkdir(parents=True, exist_ok=True)
            comparison = compare_case(
                cases_dir,
                case_id,
                output,
                a_name,
                b_name,
                sweep=SWEEP_ID,
                blind=True,
                seed=seed,
                gain_match=False,
                overwrite=True,
            )
            sidecar = output.with_suffix(".json")
            pair_choices = {}
            for editor in editors:
                policy_name = editor
                choice, details = policy_choice(
                    policy_name,
                    a_name,
                    metrics_by_policy[policy_name].get(a_name)
                    or envelope_metrics(projects["manual"], speech, POLICIES[policy_name]["recovery_ms"]),
                    b_name,
                    metrics_by_policy[policy_name].get(b_name)
                    or envelope_metrics(projects["manual"], speech, POLICIES[policy_name]["recovery_ms"]),
                )
                reason = (
                    f"{policy_name} proxy policy on blind pair {a_name} vs {b_name}: "
                    f"a score {details['a']['score']}, b score {details['b']['score']}, "
                    f"choice {choice}; human votes uncollected."
                )
                decision = record_decision(
                    cases_dir,
                    case_id,
                    comparison=sidecar,
                    choice=choice,
                    reason=reason,
                    correction_seconds=None,
                    editor=editor,
                    speaker=definition["speaker"],
                )
                recorded_decisions.append(decision)
                pair_choices[editor] = {
                    "decision": decision["index"],
                    "choice": choice,
                    "winner": (decision.get("winner") or {}).get("name"),
                    "reason": reason,
                }
            case_comparisons.append(
                {
                    "label": label,
                    "comparison_file": str(sidecar),
                    "html": str(output),
                    "a": a_name,
                    "b": b_name,
                    "blind": comparison["blind"],
                    "seed": comparison["seed"],
                    "choices": pair_choices,
                }
            )
        case_results.append(
            {
                "case_id": case_id,
                "shoot": definition["shoot"],
                "speaker": definition["speaker"],
                "speech_seconds": definition["speech"],
                "sweep_variants": [variant["name"] for variant in sweep["variants"]],
                "deduplicated": len(sweep["deduplicated"]),
                "candidates": candidates,
                "best_by_policy": best_by_policy,
                "manual_match_candidate": manual_match,
                "metrics": metrics_by_policy,
                "comparisons": case_comparisons,
            }
        )

    report = report_cases(cases_dir, material=MATERIAL)
    shoot_splits = {
        shoot: report_cases(cases_dir, material=MATERIAL, source_session=shoot)["summary"]
        for shoot in sorted({definition["shoot"] for definition in definitions})
    }
    speaker_splits = {
        speaker: report_cases(cases_dir, material=MATERIAL, speaker=speaker)["summary"]
        for speaker in sorted({definition["speaker"] for definition in definitions})
    }
    creator_splits = {
        creator: report_cases(cases_dir, material=MATERIAL, editor=creator)["summary"]
        for creator in sorted(POLICIES)
    }

    disagreements = []
    decisions_by_key: dict[tuple[str, str], list[dict]] = {}
    for decision in recorded_decisions:
        key = (decision["case_id"], str(decision.get("comparison_file")))
        decisions_by_key.setdefault(key, []).append(decision)
    for (case_id, comparison_file), items in sorted(decisions_by_key.items()):
        choices = sorted({item["choice"] for item in items})
        if len(choices) > 1:
            disagreements.append(
                {
                    "case_id": case_id,
                    "comparison_file": comparison_file,
                    "choices": [
                        {
                            "editor": item["editor"],
                            "decision": item["index"],
                            "choice": item["choice"],
                            "winner": (item.get("winner") or {}).get("name"),
                        }
                        for item in items
                    ],
                }
            )

    winning = next(
        (
            item
            for item in recorded_decisions
            if item["editor"] == "creator-clarity"
            and item["choice"] in ("a", "b")
            and item.get("winner")
            and item["winner"]["kind"] == "candidate"
        ),
        None,
    )
    if winning is None:
        raise RuntimeError("No winning candidate decision was recorded for promotion")
    promotion = promote_preset(
        cases_dir,
        winning["case_id"],
        PRESET_NAME,
        decision=winning["index"],
        description=(
            "Calibrated interview ducking: 11 dB reduction, 300 ms hold, 400 ms release "
            "on synthetic two-region speech over a continuous music bed."
        ),
        use_conditions=[
            "Single-speaker interview with discrete speech regions of at least 0.3 s separated by about 1 s of music bed",
            "Continuous music bed that should stay audible between phrases",
            "Material class demonstrated: synthetic interview cases across two shoots and two speakers",
        ],
        fallback_condition=(
            "Fall back to gentle when speech starts at timeline zero, speech is continuous, "
            "or the music bed is rhythm-critical; the archived default interview preset is "
            "available from the recorded history file."
        ),
        fallback_preset="gentle",
    )
    promoted_registry = Registry(workspace)
    entry = promoted_registry.entry("audio.duck")
    preset_data = promoted_registry.load_preset_data("audio.duck", PRESET_NAME)
    preset_payload = json.loads(Path(promotion["preset_file"]).read_text(encoding="utf8"))
    history_path = Path(promotion["history_file"])
    history_payload = json.loads(history_path.read_text(encoding="utf8"))
    example_file = Path(promotion["example_file"])
    if not example_file.is_file():
        raise RuntimeError("Promotion did not write its example")

    failure_case_id = definitions[0]["id"]
    failure_project = Store(cases_dir / failure_case_id / "snapshot.osc.json").load()
    failure_duration = str(Fraction(round(SECONDS * FPS), FPS))
    failure_edit = ComponentEdit(
        component="audio.duck",
        preset=PRESET_NAME,
        selection={"roles": {"voice": "voice", "music": "music"}},
        speech_seconds=(("0", failure_duration),),
    )
    failure_plan = plan_component(failure_project, workspace, failure_edit, promoted_registry)
    failure_metadata = failure_plan.report["metadata"]
    failure_hints = [
        {
            "kind": hint.get("kind"),
            "reason": hint.get("reason"),
            "fallback": hint.get("fallback"),
        }
        for hint in failure_plan.report.get("hints", [])
    ]
    failure_examples = {
        "executed_probe": {
            "case_id": failure_case_id,
            "material": "synthetic continuous speech starting at timeline zero",
            "preset": PRESET_NAME,
            "params": preset_data["params"],
            "planned_metadata": {
                key: failure_metadata.get(key)
                for key in (
                    "ducked_gain_db",
                    "missing_lead_in",
                    "start_clamped",
                    "end_clamped",
                    "fallback",
                    "speech_regions",
                    "music_gain_keys",
                )
            },
            "hints": failure_hints,
            "observed_failure_condition": (
                "Speech starting at frame zero has no lead-in room; the envelope clamps and "
                "warns, so the preset should not be applied unrevised to continuous narration."
            ),
        },
        "observed_regressions": report["summary"]["regressions"],
        "documented_failure_conditions": [
            "Speech starts at timeline zero or runs continuously without gaps (lead-in clamps, warning emitted).",
            "Music bed is rhythm-critical or synchronized to picture; ducking would breathe with speech.",
            "Overlapping speakers or crosstalk inside one speech region; split regions or use a sidechain instead.",
            "Real-footage aesthetic preference has not been collected; human listeners may prefer a shallower reduction.",
        ],
    }

    summary = {
        "format": CALIBRATION_FORMAT,
        "label": "synthetic",
        "quick": quick,
        "material": MATERIAL,
        "root": str(root),
        "cases_dir": str(cases_dir),
        "workspace": str(workspace),
        "policies": POLICIES,
        "limitations": [
            "Synthetic tone media exercises tooling, output records and gain envelopes; it cannot establish aesthetic quality.",
            "Decisions come from documented deterministic proxy policies, not human preference votes.",
            "Correction times are uncollected, so median correction and its bootstrap interval are unavailable; discard/tie rates and counts are reported from recorded decisions.",
        ],
        "cases": case_results,
        "report": report,
        "splits": {
            "by_shoot": shoot_splits,
            "by_speaker": speaker_splits,
            "by_creator": creator_splits,
        },
        "disagreements": disagreements,
        "promotion": promotion,
        "promoted": {
            "registry_source": entry.source,
            "manifest_version": entry.manifest.version,
            "preset_params": preset_payload["params"],
            "use_conditions": preset_payload["use_conditions"],
            "fallback": preset_payload["fallback"],
            "rollback": preset_payload["rollback"],
            "history_file_exists": history_path.is_file(),
            "history_params": history_payload.get("params"),
            "change_summary": preset_payload["change_summary"],
            "example_file": str(example_file),
        },
        "failure_examples": failure_examples,
    }
    _write_json(root / "calibration.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="Output folder for the calibration workspace")
    parser.add_argument("--quick", action="store_true", help="Run one case for a fast smoke check")
    args = parser.parse_args(argv)
    summary = run_calibration(args.folder, quick=args.quick)
    report = summary["report"]
    print(
        json.dumps(
            {
                "format": summary["format"],
                "quick": summary["quick"],
                "decision_count": report["decision_count"],
                "choice_counts": report["summary"]["choice_counts"],
                "group_count": len(report["groups"]),
                "disagreement_count": len(summary["disagreements"]),
                "preset": PRESET_NAME,
                "manifest_version": summary["promoted"]["manifest_version"],
                "rollback_history": summary["promoted"]["rollback"]["history_file"],
                "regressions": len(summary["failure_examples"]["observed_regressions"]),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
