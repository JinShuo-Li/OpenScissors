import json

import pytest

from openscissors import Project
from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    get_path_doc,
    plan_component,
    set_path_doc,
)
from openscissors.edit import ComponentEdit

CAPTION_COMPONENTS = {
    "captions.word_emphasis",
    "captions.speaker_labels",
    "captions.terminology",
    "captions.vertical_safe",
    "captions.lyrics",
}

EXAMPLES = [
    "captions/word_emphasis/examples/keywords.json",
    "captions/speaker_labels/examples/interview.json",
    "captions/terminology/examples/glossary.json",
    "captions/vertical_safe/examples/portrait.json",
    "captions/lyrics/examples/beat_lines.json",
]


def _example(relative):
    data = json.loads((BUNDLED_PACKAGES / relative).read_text(encoding="utf8"))
    return data, Project.model_validate(data["project"])


def _base_project(width=1920, height=1080, fps=24):
    return Project.model_validate(
        {
            "assets": [
                {
                    "id": "cam",
                    "path": "cam.mov",
                    "duration": 10,
                    "streams": ["video", "audio"],
                }
            ],
            "sequences": [
                {
                    "id": "main",
                    "fps": fps,
                    "width": width,
                    "height": height,
                    "tracks": [
                        {
                            "id": "V1",
                            "kind": "video",
                            "clips": [
                                {"id": "v", "asset": "cam", "span": {"start": 0, "end": 240}}
                            ],
                        },
                        {
                            "id": "A1",
                            "kind": "audio",
                            "clips": [
                                {"id": "a", "asset": "cam", "span": {"start": 0, "end": 240}}
                            ],
                        },
                    ],
                }
            ],
        }
    )


def _edit(project, root, component, **kwargs):
    return plan_component(
        project,
        root,
        ComponentEdit(op="component", component=component, **kwargs),
    )


def _apply_example(data, project, root):
    request = data["request"]
    return _edit(
        project,
        root,
        request["component"],
        instance=request.get("instance"),
        preset=request.get("preset"),
        selection=request.get("selection", {}),
        inputs=request.get("inputs", {}),
        params=request.get("params", {}),
        action="apply",
    )


def _get(project, path):
    exists, value = get_path_doc(project.model_dump(mode="json"), path)
    assert exists, path
    return value


def _manual(project, path, value):
    doc = project.model_dump(mode="json")
    set_path_doc(doc, path, value)
    return Project.model_validate(doc)


def _assert_expected(data, plan):
    for key, value in data["expected"].items():
        assert plan.instance.metadata[key] == value, key


def test_captions_family_packages_are_complete_and_presets_validate():
    registry = Registry()
    for component in CAPTION_COMPONENTS:
        entry = registry.entry(component)
        assert entry.source == "bundled"
        manifest = entry.manifest
        assert manifest.version == "1.0.0"
        assert manifest.skill == "SKILL.md"
        assert manifest.title and manifest.summary and manifest.intents
        assert registry.skill(component).startswith(f"# {component}")
        examples = registry.examples(component)
        assert examples
        for _name, example in examples.items():
            assert example["description"]
            assert example["request"]["component"] == component
            assert example["request"]["preset"] in manifest.presets
            assert example["expected"]
        params_class = registry.load_params_class(component)
        assert "properties" in registry.describe(component, ["schema"])["schema"]
        for name in manifest.presets:
            raw = registry.raw_preset_data(component, name)
            assert raw["version"] == 1 and raw["description"]
            params_class.model_validate(raw["params"])


@pytest.mark.parametrize("relative", EXAMPLES)
def test_caption_examples_apply_metadata_and_json_roundtrip(tmp_path, relative):
    data, project = _example(relative)
    original_revision = project.revision
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    assert plan.project.revision == original_revision
    assert len(plan.project.components) == 1
    assert plan.proposal.operations
    assert plan.proposal.operations[0].op == "captions"
    assert plan.proposal.operations[0].append is False
    assert plan.project.model_dump(mode="json") == json.loads(
        plan.project.model_dump_json()
    )
    assert plan.report["instance"]["metadata"] == plan.instance.metadata


def test_word_emphasis_example_ranges_styles_and_ownership(tmp_path):
    data, project = _example(EXAMPLES[0])
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    assert [(part.start, part.end, part.style) for part in seq.cues[0].emphasis] == [
        (8, 12, "WordEmphasis"),
        (24, 28, "WordEmphasis"),
    ]
    assert seq.cues[1].emphasis == ()
    style = next(item for item in seq.styles if item.name == "WordEmphasis")
    assert style.alignment == 2
    assert style.bold is True
    assert style.color == "#FFE082"
    assert style.size == 52
    assert style.font == "DejaVu Sans"
    assert any(item.name == "Default" for item in seq.styles)
    paths = {owned.path for owned in plan.instance.fields}
    assert "sequences/main/cues/cue-1/emphasis" in paths
    assert not any(path.startswith("sequences/main/cues/cue-2/") for path in paths)
    assert all(
        path.startswith("sequences/main/cues/cue-1/")
        or path.startswith("sequences/main/styles/WordEmphasis/")
        for path in paths
    )


def test_word_emphasis_ownership_override_reset_update_and_delete(tmp_path):
    data, project = _example(EXAMPLES[0])
    plan = _apply_example(data, project, tmp_path)
    override_path = "sequences/main/cues/cue-1/emphasis"
    generated = _get(plan.project, override_path)
    manual = _manual(
        plan.project, override_path, [{"start": 0, "end": 3, "style": "Default"}]
    )
    reapply = _edit(
        manual,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-news",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == override_path
    assert _get(reapply.project, override_path) == [
        {"start": 0, "end": 3, "style": "Default"}
    ]
    assert reapply.instance.metadata["match_count"] == 2

    reset = _edit(
        reapply.project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-news",
        action="reset",
        reset=(override_path,),
    )
    assert reset.report["reset"] == [override_path]
    assert _get(reset.project, override_path) == generated

    updated = _edit(
        plan.project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-news",
        action="update",
        inputs={"keywords": ["team"]},
        params={"keywords": []},
    )
    assert updated.instance.metadata["keywords"] == ["team"]
    assert updated.instance.metadata["match_count"] == 1
    assert [
        (part.start, part.end)
        for part in updated.project.sequence("main").cues[0].emphasis
    ] == [(13, 17)]

    cleared = _edit(
        updated.project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-news",
        action="update",
        inputs={"keywords": ["absent"]},
        params={"keywords": []},
    )
    assert cleared.instance.metadata["fallback"] is True
    assert cleared.instance.metadata["highlight_count"] == 0
    assert cleared.project.sequence("main").cues[0].emphasis == ()
    assert not any(
        style.name == "WordEmphasis"
        for style in cleared.project.sequence("main").styles
    )
    assert any(hint.fallback for hint in cleared.proposal.hints)
    assert cleared.instance.fields == ()

    deleted = _edit(
        plan.project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-news",
        action="delete",
    )
    restored = deleted.project.sequence("main")
    assert restored.cues[0].emphasis == ()
    assert not any(style.name == "WordEmphasis" for style in restored.styles)
    assert any(style.name == "Default" for style in restored.styles)
    assert deleted.project.components == ()


def test_word_emphasis_merges_existing_emphasis_preserves_unowned_and_errors(tmp_path):
    data, project = _example(EXAMPLES[0])
    doc = project.model_dump(mode="json")
    seq_doc = doc["sequences"][0]
    seq_doc["cues"][0]["emphasis"] = [{"start": 0, "end": 3, "style": "Default"}]
    seq_doc["cues"].append(
        {
            "id": "cue-3",
            "span": {"start": 120, "end": 168},
            "text": "Keep this.",
            "style": "Unowned",
        }
    )
    seq_doc["styles"].append({"name": "Unowned", "color": "#00FF00"})
    merged_project = Project.model_validate(doc)
    plan = _edit(
        merged_project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-merge",
        selection={"sequence": "main"},
        inputs={"keywords": ["The", "NASA"]},
        params={"keywords": []},
    )
    seq = plan.project.sequence("main")
    consent = seq.cues[0]
    assert [(part.start, part.end, part.style) for part in consent.emphasis] == [
        (0, 3, "Default"),
        (8, 12, "WordEmphasis"),
    ]
    for left, right in zip(consent.emphasis, consent.emphasis[1:], strict=False):
        assert left.end <= right.start
    for part in consent.emphasis:
        assert 0 <= part.start < part.end <= len(consent.text)
    assert plan.instance.metadata["match_count"] == 1
    assert plan.instance.metadata["matched_cues"] == 1
    assert plan.instance.metadata["existing_emphasis_count"] == 1
    assert plan.instance.metadata["unmatched_keywords"] == ["The"]
    assert any(hint.kind == "review" and not hint.fallback for hint in plan.proposal.hints)
    assert seq.cues[1].text == "Weather update at noon."
    assert seq.cues[1].emphasis == ()
    assert seq.cues[2].text == "Keep this."
    assert seq.cues[2].emphasis == ()
    unowned_style = next(style for style in seq.styles if style.name == "Unowned")
    assert unowned_style.color == "#00FF00"

    fallback = _edit(
        project,
        tmp_path,
        "captions.word_emphasis",
        instance="emphasis-none",
        selection={"sequence": "main"},
        inputs={"keywords": ["missing"]},
        params={"keywords": []},
    )
    assert fallback.proposal.operations == ()
    assert fallback.instance.metadata["fallback"] is True
    assert fallback.instance.metadata["style_names"] == []
    assert fallback.instance.metadata["highlight_count"] == 0
    assert any(hint.fallback for hint in fallback.proposal.hints)
    assert fallback.project.sequence("main").cues[0].emphasis == ()

    collision_doc = project.model_dump(mode="json")
    collision_doc["sequences"][0]["styles"].append({"name": "WordEmphasis"})
    collision_project = Project.model_validate(collision_doc)
    with pytest.raises(ValueError, match="already exists and is not owned"):
        _edit(
            collision_project,
            tmp_path,
            "captions.word_emphasis",
            instance="emphasis-collision",
            selection={"sequence": "main"},
            inputs={"keywords": ["NASA"]},
            params={"keywords": []},
        )
    with pytest.raises(ValueError, match="requires at least one keyword"):
        _edit(
            project,
            tmp_path,
            "captions.word_emphasis",
            instance="emphasis-empty",
            selection={"sequence": "main"},
            inputs={"keywords": []},
            params={"keywords": []},
        )


def test_speaker_labels_example_turns_ownership_and_delete(tmp_path):
    data, project = _example(EXAMPLES[1])
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    assert len(seq.cues) == 8
    generated = seq.cues[5:]
    assert [cue.id for cue in generated] == [
        "speaker-Host-1",
        "speaker-Guest-2",
        "speaker-Host-3",
    ]
    assert [
        (cue.span.start, cue.span.end, cue.text, cue.speaker, cue.style)
        for cue in generated
    ] == [
        (0, 48, "Interviewer", "Host", "SpeakerLabel"),
        (60, 96, "Guest", "Guest", "SpeakerLabel"),
        (120, 144, "Interviewer", "Host", "SpeakerLabel"),
    ]
    assert [cue.model_dump(mode="json") for cue in seq.cues[:5]] == [
        cue.model_dump(mode="json") for cue in project.sequence("main").cues
    ]
    style = next(item for item in seq.styles if item.name == "SpeakerLabel")
    assert style.alignment == 8
    assert style.box is False
    assert style.bold is True
    assert style.color == "#FFE082"
    assert style.size == 32
    assert style.margin == 48
    paths = {owned.path for owned in plan.instance.fields}
    assert all(
        path.startswith("sequences/main/cues/speaker-")
        or path.startswith("sequences/main/styles/SpeakerLabel/")
        for path in paths
    )

    override_path = "sequences/main/cues/speaker-Host-1/text"
    manual = _manual(plan.project, override_path, "Custom host")
    reapply = _edit(
        manual,
        tmp_path,
        "captions.speaker_labels",
        instance="speaker-interview",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == override_path
    assert _get(reapply.project, override_path) == "Custom host"
    assert reapply.instance.metadata["turn_count"] == 3
    reset = _edit(
        reapply.project,
        tmp_path,
        "captions.speaker_labels",
        instance="speaker-interview",
        action="reset",
        reset=(override_path,),
    )
    assert reset.report["reset"] == [override_path]
    assert _get(reset.project, override_path) == "Interviewer"

    lead = _edit(
        plan.project,
        tmp_path,
        "captions.speaker_labels",
        instance="speaker-interview",
        action="update",
        params={"label_mode": "lead", "lead_ms": 1000},
    )
    lead_seq = lead.project.sequence("main")
    assert [
        (cue.id, cue.span.start, cue.span.end) for cue in lead_seq.cues[5:]
    ] == [
        ("speaker-Host-1", 0, 24),
        ("speaker-Guest-2", 60, 84),
        ("speaker-Host-3", 120, 144),
    ]
    assert lead.instance.metadata["label_mode"] == "lead"

    deleted = _edit(
        plan.project,
        tmp_path,
        "captions.speaker_labels",
        instance="speaker-interview",
        action="delete",
    )
    restored = deleted.project.sequence("main")
    assert [cue.id for cue in restored.cues] == [
        "cue-a",
        "cue-b",
        "cue-c",
        "cue-d",
        "cue-e",
    ]
    assert not any(style.name == "SpeakerLabel" for style in restored.styles)
    assert deleted.project.components == ()


def test_speaker_labels_observation_grouping_max_turns_fallback_and_errors(tmp_path):
    doc = _base_project().model_dump(mode="json")
    doc["observations"] = [
        {
            "id": "w1",
            "kind": "word",
            "asset": "cam",
            "start": "0",
            "end": "1/2",
            "text": "Hello",
            "speaker": "A",
        },
        {
            "id": "w2",
            "kind": "word",
            "asset": "cam",
            "start": "1/2",
            "end": "1",
            "text": "there",
            "speaker": "A",
        },
        {
            "id": "w3",
            "kind": "word",
            "asset": "cam",
            "start": "1",
            "end": "3/2",
            "text": "Hi",
            "speaker": "B",
        },
        {
            "id": "w4",
            "kind": "word",
            "asset": "cam",
            "start": "3/2",
            "end": "2",
            "text": "again",
            "speaker": "A",
        },
        {
            "id": "w5",
            "kind": "word",
            "asset": "cam",
            "start": "3",
            "end": "7/2",
            "text": "Later",
            "speaker": "A",
        },
    ]
    project = Project.model_validate(doc)
    plan = _edit(
        project,
        tmp_path,
        "captions.speaker_labels",
        instance="labels-obs",
        selection={"sequence": "main"},
        inputs={},
        params={"max_gap_ms": 500, "max_turns": 2, "cue_prefix": "tag"},
    )
    metadata = plan.instance.metadata
    assert metadata["source_mode"] == "observations"
    assert metadata["observation_kind"] == "word"
    assert metadata["group_count"] == 4
    assert metadata["turn_count"] == 2
    assert metadata["label_count"] == 2
    assert metadata["truncated_turns"] == 2
    generated = plan.project.sequence("main").cues
    assert [(cue.id, cue.span.start, cue.span.end, cue.text) for cue in generated] == [
        ("tag-A-1", 0, 24, "A"),
        ("tag-B-2", 24, 36, "B"),
    ]

    empty_plan = _edit(
        _base_project(),
        tmp_path,
        "captions.speaker_labels",
        instance="labels-empty",
        selection={"sequence": "main"},
        inputs={},
    )
    assert empty_plan.proposal.operations == ()
    assert empty_plan.instance.metadata["fallback"] is True
    assert empty_plan.instance.metadata["label_count"] == 0
    assert any(hint.fallback for hint in empty_plan.proposal.hints)
    assert any(
        task.provider == "speaker-labels" and task.asset == "cam"
        for task in empty_plan.proposal.tasks
    )

    collision_doc = _base_project().model_dump(mode="json")
    collision_doc["sequences"][0]["styles"].append({"name": "SpeakerLabel"})
    with pytest.raises(ValueError, match="already exists and is not owned"):
        _edit(
            Project.model_validate(collision_doc),
            tmp_path,
            "captions.speaker_labels",
            instance="labels-collision",
            selection={"sequence": "main"},
            inputs={},
        )
    with pytest.raises(ValueError, match="only supports the \\{speaker\\}"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.speaker_labels",
            instance="labels-template",
            selection={"sequence": "main"},
            params={"label_template": "{name}"},
        )


def test_terminology_example_callouts_emphasis_ownership_and_delete(tmp_path):
    data, project = _example(EXAMPLES[2])
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    assert len(seq.cues) == 4
    callouts = seq.cues[2:]
    assert [cue.id for cue in callouts] == ["term-API", "term-cache"]
    assert [
        (cue.span.start, cue.span.end, cue.text, cue.speaker, cue.style)
        for cue in callouts
    ] == [
        (0, 48, "API: Application Programming Interface", "Host", "TerminologyCallout"),
        (60, 108, "cache: A fast temporary store", "Host", "TerminologyCallout"),
    ]
    assert [(part.start, part.end, part.style) for part in seq.cues[0].emphasis] == [
        (4, 7, "TermEmphasis")
    ]
    assert [(part.start, part.end, part.style) for part in seq.cues[1].emphasis] == [
        (4, 9, "TermEmphasis")
    ]
    callout_style = next(
        item for item in seq.styles if item.name == "TerminologyCallout"
    )
    assert callout_style.alignment == 8
    assert callout_style.box is True
    assert callout_style.bold is True
    assert callout_style.size == 30
    assert callout_style.margin == 44
    emphasis_style = next(item for item in seq.styles if item.name == "TermEmphasis")
    assert emphasis_style.alignment == 2
    assert emphasis_style.box is False
    assert emphasis_style.color == "#FFE082"
    paths = {owned.path for owned in plan.instance.fields}
    assert {
        path for path in paths if path.startswith("sequences/main/cues/cue-1/")
    } == {"sequences/main/cues/cue-1/emphasis"}
    assert {
        path for path in paths if path.startswith("sequences/main/cues/cue-2/")
    } == {"sequences/main/cues/cue-2/emphasis"}
    assert all(
        path.startswith(
            (
                "sequences/main/cues/cue-1/emphasis",
                "sequences/main/cues/cue-2/emphasis",
                "sequences/main/cues/term-",
                "sequences/main/styles/",
            )
        )
        for path in paths
    )

    override_path = "sequences/main/cues/cue-1/emphasis"
    manual = _manual(
        plan.project, override_path, [{"start": 0, "end": 3, "style": "Default"}]
    )
    reapply = _edit(
        manual,
        tmp_path,
        "captions.terminology",
        instance="glossary-tech",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == override_path
    assert _get(reapply.project, override_path) == [
        {"start": 0, "end": 3, "style": "Default"}
    ]
    reset = _edit(
        reapply.project,
        tmp_path,
        "captions.terminology",
        instance="glossary-tech",
        action="reset",
        reset=(override_path,),
    )
    assert reset.report["reset"] == [override_path]
    assert _get(reset.project, override_path) == [
        {"start": 4, "end": 7, "style": "TermEmphasis"}
    ]

    deleted = _edit(
        plan.project,
        tmp_path,
        "captions.terminology",
        instance="glossary-tech",
        action="delete",
    )
    restored = deleted.project.sequence("main")
    assert [cue.id for cue in restored.cues] == ["cue-1", "cue-2"]
    assert restored.cues[0].emphasis == ()
    assert restored.cues[1].emphasis == ()
    assert not any(
        style.name in ("TerminologyCallout", "TermEmphasis") for style in restored.styles
    )
    assert any(style.name == "Default" for style in restored.styles)
    assert deleted.project.components == ()


def test_terminology_observations_max_callouts_update_and_fallbacks(tmp_path):
    doc = _base_project().model_dump(mode="json")
    doc["observations"] = [
        {
            "id": "w1",
            "kind": "word",
            "asset": "cam",
            "start": "0",
            "end": "1/4",
            "text": "The",
            "speaker": "Host",
        },
        {
            "id": "w2",
            "kind": "word",
            "asset": "cam",
            "start": "1/4",
            "end": "1/2",
            "text": "API",
            "speaker": "Host",
        },
        {
            "id": "w3",
            "kind": "word",
            "asset": "cam",
            "start": "1/2",
            "end": "3/4",
            "text": "is",
            "speaker": "Host",
        },
        {
            "id": "w4",
            "kind": "word",
            "asset": "cam",
            "start": "3/4",
            "end": "1",
            "text": "fast.",
            "speaker": "Host",
        },
    ]
    project = Project.model_validate(doc)
    observed = _edit(
        project,
        tmp_path,
        "captions.terminology",
        instance="glossary-obs",
        selection={"sequence": "main"},
        inputs={"glossary": {"API": "Application Programming Interface"}},
        params={},
    )
    metadata = observed.instance.metadata
    assert metadata["source_mode"] == "observations"
    assert metadata["callout_count"] == 1
    assert metadata["match_count"] == 1
    assert metadata["emphasis_count"] == 0
    assert metadata["style_names"] == ["TerminologyCallout"]
    assert metadata["source_cue_ids"] == []
    callout = observed.project.sequence("main").cues[0]
    assert callout.id == "term-API"
    assert (callout.span.start, callout.span.end) == (0, 24)
    assert callout.text == "API: Application Programming Interface"
    assert not any(
        style.name == "TermEmphasis"
        for style in observed.project.sequence("main").styles
    )

    data, example_project = _example(EXAMPLES[2])
    capped_doc = example_project.model_dump(mode="json")
    capped_doc["sequences"][0]["cues"].append(
        {
            "id": "cue-3",
            "span": {"start": 120, "end": 168},
            "text": "HTTP requests travel fast.",
            "style": "Default",
            "speaker": "Host",
        }
    )
    capped_project = Project.model_validate(capped_doc)
    glossary = {
        "API": "Application Programming Interface",
        "cache": "A fast temporary store",
        "HTTP": "Hypertext Transfer Protocol",
    }
    capped = _edit(
        capped_project,
        tmp_path,
        "captions.terminology",
        instance="glossary-cap",
        selection={"sequence": "main"},
        inputs={"glossary": glossary},
        params={"max_callouts": 1},
    )
    assert capped.instance.metadata["callout_count"] == 1
    assert capped.instance.metadata["match_count"] == 3
    assert capped.instance.metadata["emphasis_count"] == 3
    assert capped.instance.metadata["skipped_by_limit"] == 2
    assert capped.instance.metadata["truncated"] == 2
    assert any(
        hint.kind == "review" and "max_callouts" in hint.reason
        for hint in capped.proposal.hints
    )
    updated = _edit(
        capped.project,
        tmp_path,
        "captions.terminology",
        instance="glossary-cap",
        action="update",
        params={"max_callouts": 3},
    )
    assert updated.instance.metadata["callout_count"] == 3
    assert updated.instance.metadata["skipped_by_limit"] == 0
    assert len(updated.project.sequence("main").cues) == 6

    unmatched_doc = example_project.model_dump(mode="json")
    unmatched_doc["sequences"][0]["styles"].append({"name": "Unowned"})
    unmatched_doc["sequences"][0]["cues"].append(
        {
            "id": "legacy",
            "span": {"start": 120, "end": 144},
            "text": "Untouched.",
            "style": "Unowned",
        }
    )
    unmatched_project = Project.model_validate(unmatched_doc)
    fallback = _edit(
        unmatched_project,
        tmp_path,
        "captions.terminology",
        instance="glossary-none",
        selection={"sequence": "main"},
        inputs={"glossary": {"absent": "Not present"}},
        params={},
    )
    assert fallback.proposal.operations == ()
    assert fallback.instance.metadata["fallback"] is True
    assert fallback.instance.metadata["unmatched_terms"] == ["absent"]
    assert fallback.instance.metadata["style_names"] == []
    assert any(hint.fallback for hint in fallback.proposal.hints)
    fallback_seq = fallback.project.sequence("main")
    assert fallback_seq.cues[-1].text == "Untouched."
    assert any(style.name == "Unowned" for style in fallback_seq.styles)

    with pytest.raises(ValueError, match="already exists and is not owned"):
        collision_doc = example_project.model_dump(mode="json")
        collision_doc["sequences"][0]["styles"].append(
            {"name": "TerminologyCallout"}
        )
        _edit(
            Project.model_validate(collision_doc),
            tmp_path,
            "captions.terminology",
            instance="glossary-collision",
            selection={"sequence": "main"},
            inputs={"glossary": glossary},
            params={},
        )
    with pytest.raises(ValueError, match="already exists and is not owned"):
        collision_doc = example_project.model_dump(mode="json")
        collision_doc["sequences"][0]["styles"].append({"name": "TermEmphasis"})
        _edit(
            Project.model_validate(collision_doc),
            tmp_path,
            "captions.terminology",
            instance="glossary-collision-emphasis",
            selection={"sequence": "main"},
            inputs={"glossary": glossary},
            params={},
        )
    with pytest.raises(ValueError, match="requires a non-empty definition"):
        _edit(
            example_project,
            tmp_path,
            "captions.terminology",
            instance="glossary-bad",
            selection={"sequence": "main"},
            inputs={"glossary": [{"term": "API", "definition": " "}]},
            params={},
        )
    with pytest.raises(ValueError, match="requires at least one glossary entry"):
        _edit(
            example_project,
            tmp_path,
            "captions.terminology",
            instance="glossary-empty",
            selection={"sequence": "main"},
            inputs={},
            params={},
        )


def test_vertical_safe_example_geometry_and_style_selection(tmp_path):
    data, project = _example(EXAMPLES[3])
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    metadata = plan.instance.metadata
    assert metadata["effective_vertical_fraction"] == pytest.approx(0.17)
    assert metadata["safe_width"] == 928
    assert metadata["safe_height"] == 1268
    assert metadata["scale"] == pytest.approx(0.9)
    assert metadata["size_scaled"] is True
    seq = plan.project.sequence("main")
    style = next(item for item in seq.styles if item.name == "Default")
    assert (style.margin, style.margin_x, style.size) == (326, 76, 43)
    assert style.font == "Arial"
    assert style.color == "#FFFFFF"
    assert seq.cues[0].text == "Safe margins keep captions readable."
    assert plan.project.sequence("main").cues == project.sequence("main").cues

    for width, height, orientation, margin, margin_x, fraction in [
        (1920, 1080, "landscape", 86, 115, 0.08),
        (1000, 1000, "square", 80, 60, 0.08),
        (1080, 1920, "portrait", 230, 65, 0.12),
    ]:
        geo_project = _base_project(width=width, height=height)
        geo_plan = _edit(
            geo_project,
            tmp_path,
            "captions.vertical_safe",
            instance=f"safe-{orientation}",
            selection={"sequence": "main"},
            inputs={},
            params={"side_fraction": 0.06, "vertical_fraction": 0.08, "vertical_boost": 0.04, "scale": 1.0},
        )
        geo = geo_plan.instance.metadata
        assert geo["orientation"] == orientation
        assert geo["margin"] == margin
        assert geo["margin_x"] == margin_x
        assert geo["effective_vertical_fraction"] == pytest.approx(fraction)
        assert geo["fallback"] is False
        geo_style = geo_plan.project.sequence("main").styles[0]
        assert (geo_style.margin, geo_style.margin_x, geo_style.size) == (
            margin,
            margin_x,
            48,
        )

    selected_doc = _base_project().model_dump(mode="json")
    selected_doc["sequences"][0]["styles"].append(
        {"name": "Title", "size": 60, "margin": 5, "margin_x": 2, "color": "#112233"}
    )
    selected_project = Project.model_validate(selected_doc)
    selected = _edit(
        selected_project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-title",
        selection={"sequence": "main"},
        inputs={},
        params={"style_names": ["Title"], "scale": 0.5},
    )
    assert selected.instance.metadata["style_names"] == ["Title"]
    style_map = {
        style.name: style for style in selected.project.sequence("main").styles
    }
    assert (style_map["Title"].margin, style_map["Title"].margin_x) == (86, 115)
    assert style_map["Title"].size == 30
    assert style_map["Title"].color == "#112233"
    assert (style_map["Default"].margin, style_map["Default"].margin_x) == (28, 0)
    assert style_map["Default"].size == 48
    selected_deleted = _edit(
        selected.project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-title",
        action="delete",
    )
    restored_map = {
        style.name: style for style in selected_deleted.project.sequence("main").styles
    }
    assert (restored_map["Title"].margin, restored_map["Title"].margin_x) == (5, 2)
    assert restored_map["Title"].size == 60
    assert selected_deleted.project.components == ()

    with pytest.raises(ValueError, match="Unknown caption style: Missing"):
        _edit(
            selected_project,
            tmp_path,
            "captions.vertical_safe",
            instance="safe-missing",
            selection={"sequence": "main"},
            params={"style_names": ["Missing"]},
        )
    with pytest.raises(ValueError, match="must not exceed 0.45"):
        _edit(
            selected_project,
            tmp_path,
            "captions.vertical_safe",
            instance="safe-fraction",
            selection={"sequence": "main"},
            params={"vertical_fraction": 0.4, "vertical_boost": 0.1},
        )


def test_vertical_safe_ownership_override_reset_update_fallback(tmp_path):
    data, project = _example(EXAMPLES[3])
    plan = _apply_example(data, project, tmp_path)
    reapplied = _edit(
        plan.project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-portrait",
        action="reapply",
    )
    reapplied_style = reapplied.project.sequence("main").styles[0]
    assert (reapplied_style.margin, reapplied_style.margin_x, reapplied_style.size) == (
        326,
        76,
        43,
    )

    margin_path = "sequences/main/styles/Default/margin"
    manual = _manual(plan.project, margin_path, 55)
    overridden = _edit(
        manual,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-portrait",
        action="reapply",
    )
    assert overridden.report["overrides"][0]["path"] == margin_path
    assert _get(overridden.project, margin_path) == 55
    assert overridden.project.sequence("main").styles[0].margin_x == 76
    reset = _edit(
        overridden.project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-portrait",
        action="reset",
        reset=(margin_path,),
    )
    assert reset.report["reset"] == [margin_path]
    assert _get(reset.project, margin_path) == 326

    unscaled = _edit(
        plan.project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-portrait",
        action="update",
        params={"scale": 1.0},
    )
    assert unscaled.project.sequence("main").styles[0].size == 48
    assert unscaled.instance.metadata["size_scaled"] is False
    assert "sequences/main/styles/Default/size" not in {
        owned.path for owned in unscaled.instance.fields
    }
    deleted = _edit(
        plan.project,
        tmp_path,
        "captions.vertical_safe",
        instance="safe-portrait",
        action="delete",
    )
    restored_style = deleted.project.sequence("main").styles[0]
    assert (restored_style.margin, restored_style.margin_x, restored_style.size) == (
        28,
        0,
        48,
    )
    assert deleted.project.sequence("main").cues == project.sequence("main").cues
    assert deleted.project.components == ()

    empty_doc = _base_project().model_dump(mode="json")
    empty_doc["sequences"][0]["styles"] = []
    empty_plan = _edit(
        Project.model_validate(empty_doc),
        tmp_path,
        "captions.vertical_safe",
        instance="safe-empty",
        selection={"sequence": "main"},
        inputs={},
        params={},
    )
    assert empty_plan.proposal.operations == ()
    assert empty_plan.instance.metadata["fallback"] is True
    assert empty_plan.instance.metadata["style_names"] == []
    assert any(hint.fallback for hint in empty_plan.proposal.hints)


def test_lyrics_example_ownership_update_partial_and_delete(tmp_path):
    data, project = _example(EXAMPLES[4])
    plan = _apply_example(data, project, tmp_path)
    _assert_expected(data, plan)
    seq = plan.project.sequence("main")
    assert [(cue.id, cue.span.start, cue.span.end, cue.text) for cue in seq.cues] == [
        ("lyric-1", 0, 24, "Hold the light"),
        ("lyric-2", 24, 48, "Sing it twice"),
    ]
    style = next(item for item in seq.styles if item.name == "Lyrics")
    assert style.alignment == 2
    assert style.bold is True
    assert style.color == "#FFFFFF"
    assert style.size == 56
    assert style.margin == 96
    assert plan.instance.metadata["lines"][0]["start_beat"] == 0
    assert plan.instance.metadata["lines"][0]["end_beat"] == 2
    assert plan.instance.metadata["lines"][1]["start_beat"] == 2
    assert plan.instance.metadata["lines"][1]["end_beat"] == 4
    paths = {owned.path for owned in plan.instance.fields}
    assert all(
        path.startswith("sequences/main/cues/lyric-")
        or path.startswith("sequences/main/styles/Lyrics/")
        for path in paths
    )

    updated = _edit(
        plan.project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-main",
        action="update",
        params={"beats_per_line": 1},
    )
    assert updated.instance.metadata["beats_per_line"] == 1
    assert updated.instance.metadata["line_source"] == "inputs.lines"
    assert updated.instance.metadata["timing_source"] == "beat_observations"
    assert updated.instance.metadata["fallback"] is False
    assert [
        (cue.id, cue.span.start, cue.span.end)
        for cue in updated.project.sequence("main").cues
    ] == [("lyric-1", 0, 12), ("lyric-2", 12, 24)]
    assert updated.instance.metadata["input_lines"] == [
        {"text": "Hold the light", "speaker": ""},
        {"text": "Sing it twice", "speaker": ""},
    ]

    partial = _edit(
        updated.project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-main",
        action="update",
        params={"beats_per_line": 4},
    )
    partial_meta = partial.instance.metadata
    assert partial_meta["fallback"] is True
    assert partial_meta["fallback_reason"] == "insufficient_beats"
    assert partial_meta["insufficient_beats"] is True
    assert partial_meta["line_count"] == 2
    assert partial_meta["cue_count"] == 1
    assert partial_meta["missing_line_count"] == 1
    assert any(hint.fallback for hint in partial.proposal.hints)
    assert any(task.provider == "beat-grid" for task in partial.proposal.tasks)
    partial_seq = partial.project.sequence("main")
    assert [(cue.id, cue.span.start, cue.span.end) for cue in partial_seq.cues] == [
        ("lyric-1", 0, 48)
    ]
    assert any(style.name == "Lyrics" for style in partial_seq.styles)

    override_path = "sequences/main/cues/lyric-1/text"
    manual = _manual(plan.project, override_path, "Manual line")
    reapply = _edit(
        manual,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-main",
        action="reapply",
    )
    assert reapply.report["overrides"][0]["path"] == override_path
    assert _get(reapply.project, override_path) == "Manual line"
    assert reapply.instance.metadata["cue_count"] == 2
    reset = _edit(
        reapply.project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-main",
        action="reset",
        reset=(override_path,),
    )
    assert reset.report["reset"] == [override_path]
    assert _get(reset.project, override_path) == "Hold the light"

    deleted = _edit(
        plan.project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-main",
        action="delete",
    )
    restored = deleted.project.sequence("main")
    assert restored.cues == ()
    assert not any(style.name == "Lyrics" for style in restored.styles)
    assert any(style.name == "Default" for style in restored.styles)
    assert deleted.project.components == ()


def test_lyrics_explicit_spans_beats_unowned_preservation_and_errors(tmp_path):
    doc = _base_project().model_dump(mode="json")
    doc["sequences"][0]["styles"].append({"name": "Legacy", "color": "#00FF00"})
    doc["sequences"][0]["cues"].append(
        {
            "id": "old-cue",
            "span": {"start": 0, "end": 24},
            "text": "Legacy caption",
            "style": "Legacy",
        }
    )
    project = Project.model_validate(doc)
    planned = _edit(
        project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-spans",
        selection={"sequence": "main"},
        inputs={
            "lines": ["One", "Two"],
            "spans": [{"start": 12, "end": 30}, {"start": 40, "end": 70}],
        },
        params={},
    )
    metadata = planned.instance.metadata
    assert metadata["timing_source"] == "inputs.spans"
    assert metadata["line_source"] == "inputs.lines"
    assert metadata["beat_count"] == 0
    assert metadata["fallback"] is False
    seq = planned.project.sequence("main")
    assert [(cue.id, cue.span.start, cue.span.end, cue.text) for cue in seq.cues] == [
        ("old-cue", 0, 24, "Legacy caption"),
        ("lyric-1", 12, 30, "One"),
        ("lyric-2", 40, 70, "Two"),
    ]
    assert any(style.name == "Legacy" for style in seq.styles)
    deleted = _edit(
        planned.project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-spans",
        action="delete",
    )
    restored = deleted.project.sequence("main")
    assert [cue.id for cue in restored.cues] == ["old-cue"]
    assert not any(style.name == "Lyrics" for style in restored.styles)
    assert any(style.name == "Legacy" for style in restored.styles)

    explicit_beats = _edit(
        _base_project(),
        tmp_path,
        "captions.lyrics",
        instance="lyrics-beats",
        selection={"sequence": "main"},
        inputs={"lines": ["Alpha", "Beta"], "beats": [0, 24, 48, 72, 96]},
        params={},
    )
    assert explicit_beats.instance.metadata["timing_source"] == "inputs.beats"
    assert explicit_beats.instance.metadata["beat_count"] == 5
    beat_cues = explicit_beats.project.sequence("main").cues
    assert [(cue.id, cue.span.start, cue.span.end) for cue in beat_cues] == [
        ("lyric-1", 0, 48),
        ("lyric-2", 48, 96),
    ]

    with pytest.raises(ValueError, match="exactly 2 spans"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-bad-spans",
            selection={"sequence": "main"},
            inputs={"lines": ["One", "Two"], "spans": [{"start": 0, "end": 12}]},
            params={},
        )
    with pytest.raises(ValueError, match="ordered and non-overlapping"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-overlap",
            selection={"sequence": "main"},
            inputs={
                "lines": ["One", "Two"],
                "spans": [
                    {"start": 0, "end": 20},
                    {"start": 10, "end": 30},
                ],
            },
            params={},
        )
    with pytest.raises(ValueError, match="must be an integer frame"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-bad-beats",
            selection={"sequence": "main"},
            inputs={"lines": ["One"], "beats": [0, "bad"]},
            params={},
        )
    with pytest.raises(ValueError, match="must not be blank"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-blank",
            selection={"sequence": "main"},
            inputs={"lines": ["One", " "]},
            params={},
        )
    with pytest.raises(ValueError, match="Unknown lyric line field"):
        _edit(
            _base_project(),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-field",
            selection={"sequence": "main"},
            inputs={"lines": [{"text": "One", "style": "Bad"}]},
            params={},
        )


def test_lyrics_cue_and_observation_line_sources(tmp_path):
    doc = _base_project().model_dump(mode="json")
    doc["sequences"][0]["cues"].append(
        {
            "id": "legacy-cue",
            "span": {"start": 0, "end": 24},
            "text": "Existing cue line",
            "style": "Default",
            "speaker": "Singer",
        }
    )
    doc["observations"] = [
        {"id": "b1", "kind": "beat", "asset": "cam", "start": "0"},
        {"id": "b2", "kind": "beat", "asset": "cam", "start": "1"},
    ]
    cue_project = Project.model_validate(doc)
    from_cues = _edit(
        cue_project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-cues",
        selection={"sequence": "main"},
        inputs={},
        params={},
    )
    assert from_cues.instance.metadata["line_source"] == "cues"
    assert from_cues.instance.metadata["timing_source"] == "beat_observations"
    assert from_cues.instance.metadata["cue_count"] == 1
    assert from_cues.instance.metadata["fallback"] is False
    cues = from_cues.project.sequence("main").cues
    assert [(cue.id, cue.text, cue.speaker) for cue in cues] == [
        ("legacy-cue", "Existing cue line", "Singer"),
        ("lyric-1", "Existing cue line", "Singer"),
    ]

    obs_doc = _base_project().model_dump(mode="json")
    obs_doc["observations"] = [
        {
            "id": "w1",
            "kind": "word",
            "asset": "cam",
            "start": "0",
            "end": "1/2",
            "text": "Sing",
            "speaker": "Lead",
        },
        {
            "id": "w2",
            "kind": "word",
            "asset": "cam",
            "start": "1/2",
            "end": "1",
            "text": "along",
            "speaker": "Lead",
        },
        {"id": "b1", "kind": "beat", "asset": "cam", "start": "0"},
        {"id": "b2", "kind": "beat", "asset": "cam", "start": "1/2"},
        {"id": "b3", "kind": "beat", "asset": "cam", "start": "1"},
    ]
    obs_project = Project.model_validate(obs_doc)
    from_observations = _edit(
        obs_project,
        tmp_path,
        "captions.lyrics",
        instance="lyrics-observations",
        selection={"sequence": "main"},
        inputs={},
        params={"beats_per_line": 2},
    )
    metadata = from_observations.instance.metadata
    assert metadata["line_source"] == "observations"
    assert metadata["timing_source"] == "beat_observations"
    assert metadata["beat_count"] == 3
    assert metadata["cue_count"] == 1
    assert metadata["fallback"] is False
    obs_cues = from_observations.project.sequence("main").cues
    assert [(cue.id, cue.text, cue.speaker, cue.span.start, cue.span.end) for cue in obs_cues] == [
        ("lyric-1", "Sing along", "Lead", 0, 24)
    ]


def test_lyrics_fallbacks_partial_and_style_collision(tmp_path):
    missing_lines = _edit(
        _base_project(),
        tmp_path,
        "captions.lyrics",
        instance="lyrics-no-lines",
        selection={"sequence": "main"},
        inputs={},
        params={},
    )
    assert missing_lines.proposal.operations == ()
    assert missing_lines.instance.metadata["fallback"] is True
    assert missing_lines.instance.metadata["fallback_reason"] == "no_lines"
    assert missing_lines.instance.metadata["missing_lines"] is True
    assert missing_lines.instance.metadata["cue_ids"] == []
    assert any(hint.fallback for hint in missing_lines.proposal.hints)
    assert any(
        task.provider == "word-timestamps" for task in missing_lines.proposal.tasks
    )

    missing_beats = _edit(
        _base_project(),
        tmp_path,
        "captions.lyrics",
        instance="lyrics-no-beats",
        selection={"sequence": "main"},
        inputs={"lines": ["Only line"]},
        params={},
    )
    assert missing_beats.proposal.operations == ()
    assert missing_beats.instance.metadata["fallback_reason"] == "missing_beats"
    assert missing_beats.instance.metadata["missing_beats"] is True
    assert missing_beats.instance.metadata["line_count"] == 1
    assert missing_beats.instance.metadata["missing_line_count"] == 1
    assert any(
        task.provider == "beat-grid" for task in missing_beats.proposal.tasks
    )
    assert any(hint.fallback for hint in missing_beats.proposal.hints)

    partial = _edit(
        _base_project(),
        tmp_path,
        "captions.lyrics",
        instance="lyrics-partial",
        selection={"sequence": "main"},
        inputs={"lines": ["One", "Two"], "beats": [0, 12]},
        params={},
    )
    assert partial.instance.metadata["fallback"] is True
    assert partial.instance.metadata["fallback_reason"] == "insufficient_beats"
    assert partial.instance.metadata["insufficient_beats"] is True
    assert partial.instance.metadata["cue_count"] == 1
    assert partial.instance.metadata["missing_line_count"] == 1
    assert len(partial.proposal.operations) == 1
    assert [
        (cue.id, cue.span.start, cue.span.end)
        for cue in partial.project.sequence("main").cues
    ] == [("lyric-1", 0, 12)]
    assert any(hint.fallback for hint in partial.proposal.hints)
    assert any(task.provider == "beat-grid" for task in partial.proposal.tasks)

    collision_doc = _base_project().model_dump(mode="json")
    collision_doc["sequences"][0]["styles"].append({"name": "Lyrics"})
    with pytest.raises(ValueError, match="already exists and is not owned"):
        _edit(
            Project.model_validate(collision_doc),
            tmp_path,
            "captions.lyrics",
            instance="lyrics-collision",
            selection={"sequence": "main"},
            inputs={
                "lines": ["One"],
                "spans": [{"start": 0, "end": 24}],
            },
            params={},
        )
