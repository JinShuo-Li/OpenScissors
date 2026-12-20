import json
import shutil
import sys
from pathlib import Path

import pytest

from openscissors.components import Registry

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))

import tune_calibration  # noqa: E402


@pytest.fixture(scope="module")
def calibration(tmp_path_factory):
    root = tmp_path_factory.mktemp("tune-calibration")
    summary = tune_calibration.run_calibration(root, quick=True)
    return root, summary


def test_calibration_blind_decisions_and_group_report(calibration):
    root, summary = calibration
    assert summary["format"] == "openscissors.tune.calibration/1"
    assert summary["label"] == "synthetic"
    assert summary["quick"] is True
    report = summary["report"]
    assert report["decision_count"] == 6
    assert report["summary"]["comparison_count"] == 3
    assert report["summary"]["choice_counts"] == {"a": 2, "b": 2, "tie": 2, "reject_both": 0}
    assert report["summary"]["discard_count"] == 0
    assert report["summary"]["discard_rate"] == 0.0
    assert report["summary"]["discard_rate_se"] == 0.0
    assert report["summary"]["correction_samples"] == 0
    assert report["summary"]["median_correction_seconds"] is None
    assert report["summary"]["uncertainty"]["median_correction_ci95"] is None
    assert report["summary"]["preview_cost_ms"]["total"] > 0
    assert len(report["groups"]) == 2
    assert {group["editor"] for group in report["groups"]} == {
        "creator-clarity",
        "creator-restraint",
    }
    assert all(group["decision_count"] == 3 for group in report["groups"])
    assert summary["splits"]["by_shoot"]["harbor"]["decision_count"] == 6
    assert summary["splits"]["by_speaker"]["host"]["decision_count"] == 6
    assert summary["splits"]["by_creator"]["creator-clarity"]["decision_count"] == 3
    assert summary["splits"]["by_creator"]["creator-restraint"]["decision_count"] == 3

    case = summary["cases"][0]
    assert case["case_id"] == "harbor-host"
    assert case["best_by_policy"] == {
        "creator-clarity": "candidate-03",
        "creator-restraint": "candidate-01",
    }
    clarity_metrics = case["metrics"]["creator-clarity"]
    assert clarity_metrics["candidate-03"]["depth_db"] == 11.0
    assert clarity_metrics["candidate-03"]["recovery_penalty_db"] == 0.0
    assert clarity_metrics["candidate-02"]["depth_db"] == 10.5
    assert clarity_metrics["manual"]["depth_db"] == 10.5
    assert clarity_metrics["candidate-02"]["gain_key_count"] == clarity_metrics["manual"]["gain_key_count"]
    assert case["manual_match_candidate"] == "candidate-02"
    assert len(summary["disagreements"]) == 2
    assert len(summary["failure_examples"]["observed_regressions"]) == 1

    case_payload = json.loads((root / "cases" / "harbor-host" / "case.json").read_text())
    assert case_payload["speaker"] == "host"
    assert case_payload["source_session"] == "harbor"
    assert case_payload["material"] == "synthetic-interview"
    decisions = json.loads(
        (root / "cases" / "harbor-host" / "decisions.json").read_text()
    )["decisions"]
    assert len(decisions) == 6
    assert all(item["speaker"] == "host" for item in decisions)
    assert all(item["correction_seconds"] is None for item in decisions)
    assert all("human votes uncollected" in item["reason"] for item in decisions)
    for comparison in case["comparisons"]:
        sidecar = json.loads(Path(comparison["comparison_file"]).read_text())
        assert sidecar["blind"] is True
        html = Path(comparison["html"]).read_text()
        assert "candidate-03" not in html
        assert "candidate-01" not in html
    written = json.loads((root / "calibration.json").read_text())
    assert written["format"] == summary["format"]
    assert any("human preference" in item or "human" in item for item in summary["limitations"])


def test_calibration_promotion_failure_and_rollback_history(calibration):
    root, summary = calibration
    promoted = summary["promoted"]
    assert promoted["registry_source"] == "local"
    assert promoted["manifest_version"] == "1.0.1"
    assert promoted["preset_params"]["reduction_db"] == 11.0
    assert promoted["preset_params"]["hold_ms"] == 300
    assert promoted["preset_params"]["release_ms"] == 400
    assert promoted["use_conditions"]
    assert promoted["fallback"]["preset"] == "gentle"
    assert "continuous" in promoted["fallback"]["condition"]
    assert promoted["rollback"]["previous_version"] == "1.0.0"
    assert promoted["rollback"]["history_file"] == "presets/.history/interview-1.0.0.json"
    assert promoted["history_file_exists"] is True
    assert promoted["history_params"]["reduction_db"] == 8
    assert promoted["history_params"]["hold_ms"] == 250
    assert promoted["history_params"]["release_ms"] == 600
    change = promoted["change_summary"]
    assert change["decision"] == 1
    assert change["component"] == "audio.duck"
    assert change["preset"] == "interview"
    assert change["previous_version"] == "1.0.0"
    assert change["new_version"] == "1.0.1"
    assert change["change"]["reduction_db"] == {"from": 8, "to": 11.0}
    assert Path(promoted["example_file"]).is_file()

    workspace = Path(summary["workspace"])
    registry = Registry(workspace)
    entry = registry.entry("audio.duck")
    assert entry.source == "local"
    assert entry.manifest.version == "1.0.1"
    data = registry.load_preset_data("audio.duck", "interview")
    assert data["params"]["reduction_db"] == 11.0
    history = Path(summary["promotion"]["history_file"])
    assert history.is_file()
    assert json.loads(history.read_text())["params"]["reduction_db"] == 8

    failure = summary["failure_examples"]
    probe = failure["executed_probe"]
    assert probe["preset"] == "interview"
    assert probe["planned_metadata"]["missing_lead_in"] is True
    assert probe["planned_metadata"]["start_clamped"] is True
    assert probe["planned_metadata"]["end_clamped"] is True
    assert probe["planned_metadata"]["fallback"] is False
    assert probe["planned_metadata"]["ducked_gain_db"] == -11.0
    assert probe["planned_metadata"]["music_gain_keys"] == 2
    assert any("clamped" in hint["reason"] for hint in probe["hints"])
    assert len(failure["observed_regressions"]) == 1
    regression = failure["observed_regressions"][0]
    assert regression["winner"] == "default"
    assert regression["loser"] == "candidate-03"
    assert len(failure["documented_failure_conditions"]) == 4
    assert (root / "workspace" / ".osc" / "components" / "audio" / "duck" / "examples" / "tune-interview.json").is_file()
