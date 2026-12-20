import json
import shutil
import sys
from pathlib import Path

import pytest

from openscissors.components import inspect_instances
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))

import rushes  # noqa: E402
import rushes_cut  # noqa: E402


def test_rushes_fixture_is_deterministic_and_classifies_issues(tmp_path):
    first = rushes.generate(tmp_path / "shoot-a", seconds=2.0)
    assert first["format"] == "openscissors.rushes/1"
    assert first["label"] == "synthetic"
    assert first["summary"] == {
        "total": 17,
        "usable": 11,
        "unusable": 6,
        "needs_repair": 1,
        "by_kind": {"broll": 2, "music": 1, "room_tone": 2, "take": 12},
        "by_scene": {"harbor": 8, "studio": 9},
        "by_issue": {
            "burned_in_label": 1,
            "clipped_audio": 1,
            "out_of_focus": 1,
            "overexposed": 1,
            "silent_audio": 1,
            "visual_cue_conflict": 2,
        },
    }
    by_id = {item["id"]: item for item in first["rushes"]}
    assert len(by_id) == 17
    assert len({item["fingerprint"] for item in first["rushes"]}) == 17
    assert all(len(item["fingerprint"]) == 64 for item in first["rushes"])
    for item in first["rushes"]:
        assert (tmp_path / "shoot-a" / item["file"]).is_file()
        assert item["bytes"] > 0
        assert item["duration_frames"] > 0

    take = by_id["harbor_host_a_take1"]
    assert take["usable"] is True
    assert take["needs_repair"] is True
    assert take["quality_score"] == 0.9
    issue = next(item for item in take["issues"] if item["code"] == "burned_in_label")
    assert issue["severity"] == "repair"
    assert issue["bbox"] == [10, 8, 44, 14]

    assert [item["code"] for item in by_id["harbor_host_a_blur"]["issues"]] == [
        "out_of_focus"
    ]
    assert by_id["harbor_host_a_blur"]["usable"] is False
    assert [item["code"] for item in by_id["harbor_host_a_overexposed"]["issues"]] == [
        "overexposed"
    ]
    assert by_id["harbor_host_a_take2"]["usable"] is True
    assert by_id["harbor_host_a_take2"]["issues"] == []
    for conflicting in ("harbor_cue_conflict", "studio_cue_conflict"):
        assert [
            item["code"] for item in by_id[conflicting]["issues"]
        ] == ["visual_cue_conflict"]
    assert [item["code"] for item in by_id["studio_guest_a_silent"]["issues"]] == [
        "silent_audio"
    ]
    clipped = by_id["studio_guest_a_clipped"]
    assert [item["code"] for item in clipped["issues"]] == ["clipped_audio"]
    assert clipped["metrics"]["audio"]["peak"] >= 0.999
    assert clipped["metrics"]["audio"]["clip_ratio"] > 0.1
    assert by_id["harbor_room_tone"]["usable"] is True
    assert by_id["studio_room_tone"]["usable"] is True
    assert by_id["music_bed"]["usable"] is True

    with pytest.raises(FileExistsError):
        rushes.generate(tmp_path / "shoot-a", seconds=2.0)
    with pytest.raises(ValueError):
        rushes.generate(tmp_path / "invalid", seconds=0)

    second = rushes.generate(tmp_path / "shoot-b", seconds=2.0)
    assert [item["fingerprint"] for item in second["rushes"]] == [
        item["fingerprint"] for item in first["rushes"]
    ]
    assert (tmp_path / "shoot-a" / "rushes.json").is_file()
    assert json.loads((tmp_path / "shoot-a" / "rushes.spec.json").read_text())["label"] == "synthetic"


def test_rushes_cut_evaluates_revises_and_accepts_votes(tmp_path):
    root = tmp_path / "cut"
    report = rushes_cut.generate(
        root,
        seconds=2.0,
        overwrite=True,
        render_preview=True,
        votes_path=None,
    )
    assert report["format"] == "openscissors.rushes_cut/1"
    assert report["label"] == "synthetic"
    assert report["seconds"] == 2.0
    assert report["selection"] == {
        "total": 17,
        "selected": 7,
        "excluded": 10,
        "exclusions_by_reason": {
            "alternate_angle": 2,
            "alternate_take": 2,
            "technical": 4,
            "visual_cue_conflict": 2,
        },
    }
    selection = json.loads((root / "selection.json").read_text())
    excluded = {item["id"]: item for item in selection["excluded"]}
    assert excluded["harbor_host_a_take2"]["reason"] == "alternate_take"
    assert "quality" in excluded["harbor_host_a_take2"]["detail"]
    assert excluded["studio_guest_b_take1"]["reason"] == "alternate_angle"
    assert "Camera B" in excluded["studio_guest_b_take1"]["detail"]
    assert excluded["studio_cue_conflict"]["reason"] == "visual_cue_conflict"
    assert "visual_cue_conflict" in excluded["studio_cue_conflict"]["codes"]
    assert excluded["harbor_host_a_blur"]["reason"] == "technical"
    assert "out_of_focus" in excluded["harbor_host_a_blur"]["codes"]
    selected = {item["id"] for item in selection["selected"]}
    assert {
        "harbor_host_a_take1",
        "harbor_broll_pan",
        "studio_guest_a_take1",
        "studio_broll_detail",
        "harbor_room_tone",
        "studio_room_tone",
        "music_bed",
    } == selected

    steps = report["first_cut"]["steps"]
    assert [step["component"] for step in steps] == [
        "color.match",
        "color.match",
        "rhythm.action_match",
        "dialogue.pause_compress",
        "edit.place",
        "audio.duck",
        "graphics.opening_title",
        "graphics.lower_third",
        "edit.place",
    ]
    assert all(step["changed"] for step in steps)
    first = report["first_cut"]["evaluation"]
    assert first["acceptable"] is False
    assert first["meaning_error_count"] == 0
    assert first["manual_correction_count"] == 9
    assert first["audio_covered"] is True
    assert first["gaps"] == []
    assert first["sync_drift_frames"] == 0.0
    assert first["titles"]["opening_title"]["fallback"] is False
    assert first["titles"]["opening_title"]["fade_fits_span"] is True
    assert first["titles"]["lower_third"]["fallback"] is False
    assert first["repair"]["present"] is True
    assert first["preference"]["status"] == "uncollected"
    assert first["preference"]["format"] == "openscissors.rushes_votes/1"
    assert first["render_check"]["artifact_bbox"] == [10, 8, 44, 14]

    revised = report["revised_cut"]
    assert revised["acceptable"] is True
    assert revised["meaning_error_count"] == 0
    assert revised["manual_correction_count"] == 0
    assert revised["audio_covered"] is True
    assert revised["sync_drift_frames"] == 0.0
    assert revised["elapsed_seconds"] > 0
    assert revised["render_check"]["artifact_visible"] is False
    assert revised["render_check"]["magenta_pixels_in_artifact_region"] == 0
    assert report["timings"]["generate_and_log_rushes_seconds"] > 0
    assert report["timings"]["acceptable_revision_wall_seconds"] > 0

    evaluation = json.loads((root / "evaluation.json").read_text())
    corrections = evaluation["manual_corrections"]
    assert {item["target"] for item in corrections} == {
        "component:duck",
        "component:lower_third",
        "component:match_harbor",
        "component:match_studio",
        "component:opening_title",
        "clip:repair_patch",
    }
    assert {item["apply"] for item in corrections} == {
        "component_reapply",
        "ordinary_picture",
    }
    assert evaluation["audio_continuity"]["sync"]["in_sync"] is True
    assert evaluation["audio_continuity"]["sync"]["max_drift_frames"] == 0.0
    assert evaluation["meaning_errors"] == []
    assert evaluation["titles"]["opening_title"]["line_count"] == 3
    assert evaluation["titles"]["lower_third"]["line_count"] == 2
    assert evaluation["repair"]["present"] is True
    for name in (
        "rushes/rushes.json",
        "selection.json",
        "first_cut.osc.json",
        "reference_cut.osc.json",
        "revised.osc.json",
        "evaluation.json",
        "revision.json",
        "votes_template.json",
        "report.json",
        "first_cut.mp4",
        "reference_cut.mp4",
        "revised.mp4",
    ):
        assert (root / name).is_file(), name

    store = Store(root / "first_cut.osc.json")
    project = store.load()
    components = {item.id for item in project.components}
    assert {
        "match_harbor",
        "match_studio",
        "action_cut",
        "pause_compress",
        "duck",
        "opening_title",
        "lower_third",
    } <= components
    instances = inspect_instances(project)
    assert isinstance(instances["overrides"], list)
    assert any(
        override["instance"] == "action_cut" for override in instances["overrides"]
    )
    revision = json.loads((root / "revision.json").read_text())
    assert revision["acceptable"] is True
    assert revision["manual_correction_count"] == 0
    assert len(revision["meaning_errors"]) == 0
    assert revision["audio_continuity"]["covered"] is True
    assert revision["revision"]["measurement"] == "synthetic_scripted_revision"
    assert len(revision["revision"]["applied"]) == 6
    template = json.loads((root / "votes_template.json").read_text())
    assert template["format"] == "openscissors.rushes_votes/1"
    assert template["votes"][0]["preference"] == "first_cut|reference|tie|reject_both"

    votes_path = tmp_path / "votes.json"
    votes_payload = {
        "format": "openscissors.rushes_votes/1",
        "votes": [
            {
                "evaluator": "reviewer-a",
                "timestamp": "2026-12-20T10:00:00Z",
                "scope": "cut",
                "preference": "first_cut",
                "reason": "clear opening",
            },
            {
                "evaluator": "reviewer-b",
                "timestamp": "2026-12-20T10:05:00Z",
                "scope": "audio",
                "preference": "reference",
                "reason": "smoother duck recovery",
            },
            {
                "evaluator": "reviewer-c",
                "timestamp": "2026-12-20T10:10:00Z",
                "scope": "cut",
                "preference": "tie",
                "reason": "equivalent on synthetic fixture",
            },
            {
                "evaluator": "reviewer-d",
                "timestamp": "2026-12-20T10:15:00Z",
                "scope": "cut",
                "preference": "reject_both",
                "reason": "tone media not useful",
            },
        ],
    }
    votes_path.write_text(json.dumps(votes_payload))
    votes = rushes_cut.load_votes(votes_path)
    assert votes["status"] == "collected"
    assert votes["count"] == 4
    assert votes["counts"] == {
        "first_cut": 1,
        "reference": 1,
        "tie": 1,
        "reject_both": 1,
    }
    assert votes["by_scope"]["cut"]["tie"] == 1
    assert votes["by_scope"]["audio"]["reference"] == 1

    reference_project = Store(root / "reference_cut.osc.json").load()
    revised_project = Store(root / "revised.osc.json").load()
    log = json.loads((root / "rushes" / "rushes.json").read_text())
    collected = rushes_cut.evaluate_cut(
        revised_project,
        reference_project,
        log,
        votes=votes,
    )
    assert collected["preference"]["status"] == "collected"
    assert collected["preference"]["counts"]["reject_both"] == 1
    assert collected["acceptable"] is True
    assert rushes_cut.manual_corrections(revised_project, reference_project) == []
    assert rushes_cut.meaning_errors(revised_project, reference_project, log) == []

    bad_votes = tmp_path / "bad-votes.json"
    bad_payload = {
        "format": "openscissors.rushes_votes/1",
        "votes": [{"evaluator": "x", "preference": "maybe"}],
    }
    bad_votes.write_text(json.dumps(bad_payload))
    with pytest.raises(ValueError):
        rushes_cut.load_votes(bad_votes)
    bad_format = tmp_path / "bad-format.json"
    bad_format.write_text(json.dumps({"format": "wrong", "votes": []}))
    with pytest.raises(ValueError):
        rushes_cut.load_votes(bad_format)
