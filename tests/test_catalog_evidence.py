import json
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))

import catalog_evidence  # noqa: E402


@pytest.fixture(scope="module")
def evidence(tmp_path_factory):
    root = tmp_path_factory.mktemp("catalog-evidence")
    summary = catalog_evidence.run_catalog_evidence(root, quick=True)
    return root, summary


def test_catalog_evidence_covers_all_components_with_separated_evidence(evidence):
    root, summary = evidence
    assert summary["format"] == "openscissors.catalog.evidence/1"
    assert summary["label"] == "synthetic"
    assert summary["quick"] is True
    assert summary["component_count"] == 48
    assert summary["preset_count"] == 166
    assert summary["example_count"] == 49
    assert summary["recipe_count"] == 166
    status = summary["evidence_status"]
    assert status["schema_validity"] == {
        "valid_components": 48,
        "invalid_components": 0,
        "presets_checked": 166,
        "examples_checked": 49,
    }
    synthetic = status["synthetic_media_behavior"]
    assert synthetic["status"] == "exercised"
    assert synthetic["label"] == "synthetic"
    assert synthetic["real_footage"] is False
    assert synthetic["examples_planned"] == 49
    assert synthetic["examples_committed"] == 49
    assert synthetic["expected_matches"] == 49
    assert status["real_media"]["status"] == "uncollected"
    assert status["editorial_preference"]["status"] == "uncollected"
    assert summary["schema_errors"] == []

    coverage = summary["coverage"]
    assert coverage == {
        "components_with_examples": 48,
        "components_with_recovery_path": 48,
        "components_with_editable_output": 48,
        "recipes_total": 166,
        "recipes_with_example": 166,
        "recipes_with_direct_example": 49,
        "recipes_without_direct_example": 117,
        "recipes_with_recovery_path": 166,
        "recipes_complete": 165,
        "recipes_failed": 1,
    }
    assert len(summary["failure_modes"]) == 1
    failure = summary["failure_modes"][0]
    assert failure["kind"] == "recipe_plan_failed"
    assert failure["component"] == "dialogue.alternate_take"
    assert failure["preset"] == "earlier-audio"
    assert "source_in before zero" in failure["error"]
    assert all(item["reason"] for item in summary["fallback_hint_observations"])

    fixture_files = {item["name"]: item for item in summary["fixture"]["files"]}
    assert set(fixture_files) == {
        "action.mov",
        "cam.mov",
        "cama.mov",
        "camb.mov",
        "take2.mov",
        "mic.wav",
        "mix.wav",
        "music.wav",
        "score.wav",
        "talk.wav",
        "tone.wav",
        "voice.wav",
    }
    for name, item in fixture_files.items():
        path = root / "fixture" / name
        assert path.is_file()
        assert path.stat().st_size == item["bytes"]
        assert catalog_evidence._sha256(path) == item["sha256"]
    written = json.loads((root / "catalog_evidence.json").read_text())
    assert written["format"] == summary["format"]

    components = {item["id"]: item for item in summary["components"]}
    assert len(components) == 48
    for component in components.values():
        assert component["schema_evidence"]["status"] == "valid"
        assert component["recovery_path"]["notes"]
        assert component["real_media_evidence"]["status"] == "uncollected"
        assert component["editorial_preference_evidence"]["status"] == "uncollected"
        assert component["synthetic_media_evidence"]["behavior_not_real_footage"] is True
        examples = component["synthetic_media_evidence"]["examples"]
        assert examples
        for example in examples:
            assert example["ok"] is True
            assert example["changed"] is True
            assert not example["expected_mismatches"]
            assert example["owned_fields"]["count"] > 0 or example["operation_count"] > 0
            commit = example["commit"]
            assert commit["ok"] is True
            assert commit["revision_after"] == commit["revision_before"] + 1
            assert commit["instance_persisted"] is True
            assert commit["overrides"] == 0
            assert (root / commit["path"]).is_file()
        recipes = component["synthetic_media_evidence"]["recipes"]
        assert len(recipes) == len(component["manifest"]["presets"])
        for recipe in recipes:
            assert recipe["example"]["package_example"]
            assert recipe["recovery_path"]["notes"]
            assert recipe["editable_output"]["status"] in ("planned", "failed")
            if recipe["ok"]:
                assert recipe["editable_output"]["changed"] is True
                assert (
                    recipe["editable_output"]["owned_fields"] > 0
                    or recipe["editable_output"]["operations"]
                )
                assert recipe["editable_output"]["commit"] == {
                    "status": "skipped_quick",
                    "ok": None,
                }
            else:
                assert recipe["editable_output"]["status"] == "failed"

    rankings = summary["rankings"]
    assert len(rankings["by_frequency"]) == 48
    assert len(rankings["by_correction_cost"]) == 48
    assert len(rankings["by_priority"]) == 48
    assert [row["rank"] for row in rankings["by_frequency"]] == list(range(1, 49))
    assert [row["rank"] for row in rankings["by_correction_cost"]] == list(range(1, 49))
    assert [row["rank"] for row in rankings["by_priority"]] == list(range(1, 49))
    assert [
        row["score"] for row in rankings["by_frequency"]
    ] == sorted((row["score"] for row in rankings["by_frequency"]), reverse=True)
    assert [
        row["score"] for row in rankings["by_correction_cost"]
    ] == sorted((row["score"] for row in rankings["by_correction_cost"]), reverse=True)
    for row in rankings["by_frequency"]:
        component = components[row["component"]]
        freq = component["metrics"]["frequency_proxy"]
        expected = (
            3 * freq["examples"]
            + 2 * freq["presets"]
            + freq["cross_package_mentions"]
            + freq["workflow_mentions"]
        )
        assert freq["score"] == expected == row["score"]
        cost = component["metrics"]["correction_cost_proxy"]
        recomputed = round(
            cost["params"]
            + cost["mean_owned_fields"]
            + cost["mean_operations"]
            + 2 * cost["mean_generated_assets"],
            2,
        )
        assert cost["score"] == recomputed
        assert component["metrics"]["priority_score"] == round(
            freq["score"] * cost["score"], 2
        )
        assert component["ranks"]["frequency"] == next(
            item["rank"]
            for item in rankings["by_frequency"]
            if item["component"] == row["component"]
        )
