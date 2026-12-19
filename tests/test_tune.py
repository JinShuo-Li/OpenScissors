import json
from pathlib import Path

import pytest

from openscissors.components import Registry, plan_component
from openscissors.edit import ComponentEdit
from openscissors.store import Store
from openscissors.tune import (
    CASE_FORMAT,
    COMPARE_FORMAT,
    REPORT_FORMAT,
    SWEEP_FORMAT,
    compare_case,
    create_case,
    promote_preset,
    record_decision,
    report_cases,
    sweep_case,
)


@pytest.fixture
def tuning_case(tmp_path, media_cut):
    store = Store(tmp_path / "cut.osc.json")
    store.create(media_cut)
    store.create_branch("manual")
    store.branch_commit("manual", dict(op="mix", settings=dict(gain_db=-6)))
    cases = tmp_path / "cases"
    case = create_case(
        store,
        "push-case",
        "rhythm.still_push_pull",
        selection={"clips": ["base"]},
        intent="Tune the still push for the intro",
        material="synthetic",
        source_session="session-a",
        editor="alice",
        protected=["voice"],
        reference="current",
        manual="branch:manual",
        cases_dir=cases,
    )
    return store, cases, case


def test_case_snapshot_captures_fingerprints_reference_and_intent(tmp_path, tuning_case):
    _store, cases, case = tuning_case
    assert case["format"] == CASE_FORMAT
    assert case["request"]["component"] == "rhythm.still_push_pull"
    assert case["request"]["selection"]["clips"] == ["base"]
    assert case["intent"] == "Tune the still push for the intro"
    assert case["material"] == "synthetic"
    assert case["source_session"] == "session-a"
    assert case["editor"] == "alice"
    assert case["protected"] == ["voice"]
    assert case["reference"]["file"] == "reference.osc.json"
    assert case["manual"]["file"] == "manual.osc.json"
    assert set(case["source_fingerprints"]) == {"red", "blue"}
    for entry in case["source_manifest"]["assets"]:
        assert case["source_fingerprints"][entry["id"]] == entry["fingerprint"]
        assert len(entry["fingerprint"]) == 64
    case_dir = cases / "push-case"
    assert (case_dir / "case.json").is_file()
    assert (case_dir / "snapshot.osc.json").is_file()
    assert (case_dir / "reference.osc.json").is_file()
    assert (case_dir / "manual.osc.json").is_file()
    snapshot = Store(case_dir / "snapshot.osc.json").load()
    manual = Store(case_dir / "manual.osc.json").load()
    assert manual != snapshot
    assert Store(case_dir / "snapshot.osc.json").load() == snapshot
    with pytest.raises(FileExistsError):
        create_case(
            _store,
            "push-case",
            "rhythm.still_push_pull",
            selection={"clips": ["base"]},
            cases_dir=cases,
        )


def test_sweep_generates_isolated_deduplicated_variants_and_window_previews(
    tmp_path, tuning_case
):
    _store, cases, _case = tuning_case
    sweep = sweep_case(
        cases,
        "push-case",
        "grid-one",
        grid={"end_scale": [1.12, 1.2, 1.2]},
        context_seconds=0.5,
        render_previews=True,
    )
    assert sweep["format"] == SWEEP_FORMAT
    assert [variant["name"] for variant in sweep["variants"]] == [
        "default",
        "candidate-01",
        "reference",
        "manual",
    ]
    assert sweep["name_order"] == [
        "default",
        "candidate-01",
        "reference",
        "manual",
    ]
    assert sweep["context_frames"] == 12
    assert sweep["viewport"] == {"start": 0, "end": 48}
    assert len(sweep["deduplicated"]) == 2
    assert sweep["deduplicated"][0]["same_as"] == "default"
    assert sweep["deduplicated"][1]["same_as"] == "candidate-01"
    variants = {item["name"]: item for item in sweep["variants"]}
    assert variants["default"]["params"]["end_scale"] == pytest.approx(1.12)
    assert variants["candidate-01"]["params"]["end_scale"] == pytest.approx(1.2)
    assert variants["reference"]["params"] is None
    assert variants["manual"]["params"] is None
    assert sweep["rendered"] is True
    assert sweep["total_frames"] == 48 * 4
    assert sweep["total_render_ms"] > 0
    sweep_dir = cases / "push-case" / "sweeps" / "grid-one"
    assert (sweep_dir / "sweep.json").is_file()
    for item in sweep["variants"]:
        project_file = sweep_dir / item["project_file"]
        preview_file = sweep_dir / item["preview_file"]
        assert project_file.is_file() and preview_file.is_file()
        assert item["preview"]["frames"] == 48
        assert item["preview"]["render_ms"] > 0
        assert set(item["preview"]["cache"]) >= {"hits", "misses"}
        project = Store(project_file).load()
        keys = project.sequence("main").tracks[0].clips[0].picture.keys
        if item["name"] in ("default", "candidate-01"):
            assert keys
        else:
            assert keys == ()
    snapshot = Store(cases / "push-case" / "snapshot.osc.json").load()
    assert snapshot.sequence("main").tracks[0].clips[0].picture.keys == ()
    with pytest.raises(FileExistsError):
        sweep_case(cases, "push-case", "grid-one", grid={"end_scale": [1.3]})


def test_compare_overlays_blind_viewer_record_and_grouped_report(tmp_path, tuning_case):
    _store, cases, _case = tuning_case
    sweep_case(
        cases,
        "push-case",
        "grid-one",
        grid={"end_scale": [1.2]},
        context_seconds=0.5,
        render_previews=True,
    )
    output = tmp_path / "review.html"
    comparison = compare_case(
        cases,
        "push-case",
        output,
        "default",
        "candidate-01",
        sweep="grid-one",
        blind=True,
        seed=5,
    )
    assert comparison["format"] == COMPARE_FORMAT
    assert comparison["blind"] is True and comparison["seed"] == 5
    assert comparison["variants"]["a"]["name"] == "default"
    assert comparison["variants"]["b"]["name"] == "candidate-01"
    assert comparison["window"] == {"start": 0, "end": 48}
    overlays = comparison["overlays"]
    for key in ("a", "b"):
        waveform = overlays["waveforms"][key]
        assert len(waveform["bins"]) == 64
        assert waveform["samples"] > 0 and waveform["rms_db"] is not None
        assert overlays["source_time"][key]
        assert "subtitle_bounds" in overlays and key in overlays["subtitle_bounds"]
        scope_file = output.with_name(f"review-{key}-scopes.png")
        assert scope_file.is_file()
        assert overlays["scopes"][key]["file"] == f"review-{key}-scopes.png"
    page = output.read_text(encoding="utf8")
    assert "Variant 1 vs Variant 2" in page
    assert "candidate-01" not in page
    sidecar = json.loads(output.with_suffix(".json").read_text(encoding="utf8"))
    assert sidecar["case_id"] == "push-case"
    assert sidecar["overlays"]["waveforms"]["a"]["bins"] == overlays["waveforms"]["a"]["bins"]
    assert Path(sidecar["previews"]["a"]).is_file()
    assert Path(sidecar["previews"]["b"]).is_file()

    decision = record_decision(
        cases,
        "push-case",
        comparison=output.with_suffix(".json"),
        choice="b",
        reason="cleaner push",
        manual_diff={"end_scale": 1.24},
        correction_seconds=42.5,
    )
    assert decision["index"] == 1
    assert decision["winner"]["name"] == "candidate-01"
    assert decision["loser"]["name"] == "default"
    assert decision["parameter_diff"]["end_scale"] == {"from": 1.12, "to": 1.2}
    assert decision["manual_diff"] == {"end_scale": 1.24}
    assert decision["correction_seconds"] == pytest.approx(42.5)
    assert decision["preview_cost_ms"] > 0
    winner_file = cases / "push-case" / decision["winner_project_file"]
    assert winner_file.is_file()
    winner = Store(winner_file).load()
    assert winner.sequence("main").tracks[0].clips[0].picture.keys

    tie = record_decision(
        cases,
        "push-case",
        a="default",
        b="candidate-01",
        sweep="grid-one",
        choice="tie",
        reason="nearly identical",
        correction_seconds=15.0,
    )
    assert tie["index"] == 2 and tie["winner"] is None
    assert tie["winner_project_file"] is None
    rejected = record_decision(
        cases,
        "push-case",
        a="default",
        b="candidate-01",
        sweep="grid-one",
        choice="reject_both",
        reason="both too tight",
        correction_seconds=30.0,
    )
    assert rejected["index"] == 3 and rejected["choice"] == "reject_both"

    report = report_cases(cases, case_id="push-case")
    assert report["format"] == REPORT_FORMAT
    assert report["decision_count"] == 3
    summary = report["summary"]
    assert summary["choice_counts"] == {"a": 0, "b": 1, "tie": 1, "reject_both": 1}
    assert summary["discard_count"] == 1
    assert summary["discard_rate"] == pytest.approx(1 / 3, abs=1e-6)
    assert summary["median_correction_seconds"] == pytest.approx(30.0)
    assert summary["upper_tail_correction_seconds"] == pytest.approx(40.0)
    assert len(summary["uncertainty"]["median_correction_ci95"]) == 2
    assert summary["preview_cost_ms"]["total"] > 0
    assert summary["preview_cost_ms"]["median"] == 0.0
    assert len(summary["regressions"]) == 1
    assert summary["regressions"][0]["decision"] == 3
    assert len(report["groups"]) == 1
    group = report["groups"][0]
    assert group["material"] == "synthetic"
    assert group["source_session"] == "session-a"
    assert group["editor"] == "alice"
    assert group["decision_count"] == 3
    assert report_cases(cases, material="other")["decision_count"] == 0


def test_promote_writes_units_conditions_fallback_example_and_rollback(
    tmp_path, tuning_case
):
    store, cases, _case = tuning_case
    sweep_case(
        cases,
        "push-case",
        "grid-one",
        grid={"end_scale": [1.2]},
        render_previews=False,
    )
    record_decision(
        cases,
        "push-case",
        a="default",
        b="candidate-01",
        sweep="grid-one",
        choice="b",
        reason="cleaner push",
        manual_diff={"end_scale": 1.24},
        correction_seconds=12.0,
    )
    promoted = promote_preset(
        cases,
        "push-case",
        "default",
        decision=1,
        use_conditions=["Centered push on synthetic interview clips"],
        fallback_condition="Use gentle motion when the subject is near an edge",
        fallback_preset="gentle",
    )
    assert promoted["previous_version"] == "1.0.0"
    assert promoted["new_version"] == "1.0.1"
    assert promoted["fallback"] == {
        "preset": "gentle",
        "condition": "Use gentle motion when the subject is near an edge",
    }
    assert promoted["use_conditions"] == ["Centered push on synthetic interview clips"]
    assert promoted["change_summary"]["change"]["end_scale"] == {
        "from": 1.12,
        "to": 1.2,
    }
    package_dir = Path(promoted["package_dir"])
    assert package_dir == tmp_path / ".osc" / "components" / "rhythm" / "still_push_pull"
    history = Path(promoted["history_file"])
    assert history.is_file()
    assert json.loads(history.read_text())["params"]["end_scale"] == pytest.approx(1.12)
    assert Path(promoted["example_file"]).is_file()
    assert Path(promoted["change_summary_file"]).is_file()
    registry = Registry(store.path.parent)
    entry = registry.entry("rhythm.still_push_pull")
    assert entry.source == "local"
    assert entry.manifest.version == "1.0.1"
    raw = registry.raw_preset_data("rhythm.still_push_pull", "default")
    assert raw["params"]["end_scale"] == pytest.approx(1.2)
    assert raw["units"]["end_scale"]["description"]
    assert raw["use_conditions"] == ["Centered push on synthetic interview clips"]
    assert raw["fallback"]["preset"] == "gentle"
    assert raw["rollback"]["previous_version"] == "1.0.0"
    assert raw["rollback"]["history_file"]
    assert registry.load_preset_data("rhythm.still_push_pull", "default")["params"][
        "end_scale"
    ] == pytest.approx(1.2)
    examples = registry.examples("rhythm.still_push_pull")
    assert "tune-default" in examples
    assert examples["tune-default"]["request"]["preset"] == "default"
    example_path = Path(promoted["example_file"])
    example = json.loads(example_path.read_text())
    plan = plan_component(
        plan_component_project(example, tmp_path),
        store.path.parent,
        ComponentEdit.model_validate(
            {"op": "component", **example["request"], "action": "apply"}
        ),
        registry,
    )
    assert plan.project.sequence("main").tracks[0].clips[0].picture.keys

    second = promote_preset(
        cases,
        "push-case",
        "default",
        decision=1,
        description="Second tune",
        use_conditions=["Centered push on synthetic interview clips"],
        fallback_condition="Use gentle motion when the subject is near an edge",
        fallback_preset="gentle",
    )
    assert second["previous_version"] == "1.0.1"
    assert second["new_version"] == "1.0.2"
    assert Path(second["history_file"]).is_file()
    assert Path(promoted["history_file"]).is_file()
    tie = record_decision(
        cases,
        "push-case",
        a="default",
        b="candidate-01",
        sweep="grid-one",
        choice="tie",
        reason="no preference",
    )
    with pytest.raises(ValueError, match="tie or rejected"):
        promote_preset(cases, "push-case", "other", decision=tie["index"])


def plan_component_project(example, tmp_path):
    from openscissors.model import Project

    project = Project.model_validate(example["project"])
    return project


def test_tune_cli_case_sweep_record_and_report(tmp_path, project, capsys, monkeypatch):
    from openscissors.cli import main

    path = tmp_path / "cut.osc.json"
    store = Store(path)
    store.create(project)
    monkeypatch.chdir(tmp_path)

    def call(*arguments):
        assert main(["-p", str(path), *arguments]) == 0
        return json.loads(capsys.readouterr().out)

    created = call(
        "tune",
        "case",
        "cli-case",
        "rhythm.still_push_pull",
        "--clip",
        "one",
        "--intent",
        "CLI tuning",
        "--material",
        "m1",
        "--editor",
        "bob",
    )
    assert created["format"] == CASE_FORMAT
    swept = call(
        "tune",
        "sweep",
        "cli-case",
        "--id",
        "cli-sweep",
        "--grid",
        '{"end_scale":[1.22]}',
        "--no-render-previews",
    )
    assert [item["name"] for item in swept["variants"]] == [
        "default",
        "candidate-01",
        "reference",
    ]
    assert swept["rendered"] is False and swept["total_frames"] == 0
    recorded = call(
        "tune",
        "record",
        "cli-case",
        "--a",
        "default",
        "--b",
        "candidate-01",
        "--sweep",
        "cli-sweep",
        "--choice",
        "tie",
        "--reason",
        "same acceptance",
        "--correction-seconds",
        "3.5",
    )
    assert recorded["choice"] == "tie"
    reported = call("tune", "report", "cli-case")
    assert reported["decision_count"] == 1
    assert reported["summary"]["median_correction_seconds"] == pytest.approx(3.5)
    assert reported["groups"][0]["editor"] == "bob"
