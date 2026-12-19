import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from openscissors import Project, Sequence
from openscissors.components import (
    InspectionHint,
    Proposal,
    Registry,
    TaskRequest,
    flatten_tokens,
    handle_availability,
    inspect_package,
    load_studio,
    parse_studio_tokens,
)
from openscissors.model import ComponentSelection
from openscissors.timing import FrameRange


def _write_local_package(
    root: Path,
    directory: str,
    manifest: str,
    *,
    files: dict[str, str] | None = None,
) -> Path:
    base = root / ".osc" / "components" / directory
    base.mkdir(parents=True)
    (base / "component.toml").write_text(manifest, encoding="utf8")
    for name, text in (files or {}).items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf8")
    return base


def test_manifest_is_read_declaratively_without_executing_package_code(tmp_path):
    marker = tmp_path / "marker"
    _write_local_package(
        tmp_path,
        "noexec",
        """
id = "local.noexec"
version = "1.2.3"
title = "No exec"
summary = "Package scripts must stay dormant until a build or schema request."
intents = ["probe"]
selection = ["track"]
builder = "build.py"
params = "params.py"
presets = ["one"]
providers = ["local"]
tokens = { brand = { primary = "#112233" }, nested = { value = 2 } }
cost = { class = "local" }
""",
        files={
            "params.py": (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('params')\n"
                "raise RuntimeError('params executed')\n"
            ),
            "build.py": (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('build')\n"
                "raise RuntimeError('builder executed')\n"
            ),
            "presets/one.toml": (
                'description = "One"\n'
                "tokens = { brand = { primary = \"#445566\" } }\n"
                "[params]\n"
                "amount = 3\n"
            ),
            "examples/demo.json": '{"request": {"component": "local.noexec"}}',
            "SKILL.md": "# local.noexec\n\nUse it.\n",
        },
    )
    registry = Registry(tmp_path)
    manifest = inspect_package(tmp_path / ".osc/components/noexec")
    assert manifest.id == "local.noexec" and manifest.version == "1.2.3"
    assert manifest.tokens["brand"] == {"primary": "#112233"}

    entries = registry.entries()
    assert entries["local.noexec"].source == "local"
    assert entries["local.noexec"].directory.name == "noexec"
    assert registry.list("probe")[0]["id"] == "local.noexec"
    assert registry.list(intent="probe")[0]["summary"].startswith("Package scripts")
    detail = registry.describe(
        "local.noexec", ["presets", "examples", "skill", "cost"]
    )
    assert detail["manifest"]["title"] == "No exec"
    assert detail["source"] == "local"
    assert detail["cost"] == {"class": "local"}
    assert detail["examples"]["demo"]["request"]["component"] == "local.noexec"
    assert "Use it." in detail["skill"]
    preset = registry.load_preset_data("local.noexec", "one")
    assert preset["params"] == {"amount": 3}
    assert preset["tokens"] == {"brand.primary": "#445566"}
    assert preset["description"] == "One"
    assert registry.raw_preset_data("local.noexec", "one")["params"]["amount"] == 3
    assert registry.describe("local.noexec", [])["source"] == "local"
    assert not marker.exists()

    with pytest.raises(RuntimeError, match="params executed"):
        registry.describe("local.noexec", ["schema"])
    assert marker.read_text() == "params"
    with pytest.raises(RuntimeError, match="builder executed"):
        registry.load_builder("local.noexec")
    assert marker.read_text() == "build"


def test_flatten_tokens_and_manifest_validation():
    assert flatten_tokens({"brand": {"color": {"primary": "#fff"}}, "count": 2}) == {
        "brand.color.primary": "#fff",
        "count": 2,
    }
    with pytest.raises(ValueError, match="Missing component.toml"):
        inspect_package("/nonexistent/package")


def test_preset_declaration_errors_and_missing_manifest_are_explicit(tmp_path):
    _write_local_package(
        tmp_path,
        "broken",
        'id = "local.broken"\nversion = "1.0.0"\npresets = ["missing"]\n',
    )
    registry = Registry(tmp_path)
    with pytest.raises(ValueError, match="Unknown preset nope"):
        registry.load_preset_data("local.broken", "nope")
    with pytest.raises(ValueError, match="declares preset missing but its file is missing"):
        registry.load_preset_data("local.broken", "missing")
    with pytest.raises(ValueError, match="Unknown component"):
        registry.manifest("local.unknown")


def test_local_packages_override_bundled_ids_and_duplicates_in_one_directory_fail(
    tmp_path,
):
    _write_local_package(
        tmp_path,
        "shadow",
        'id = "audio.duck"\nversion = "9.0.0"\ntitle = "Local duck"\n',
    )
    registry = Registry(tmp_path)
    assert registry.manifest("audio.duck").version == "9.0.0"
    assert registry.entry("audio.duck").source == "local"

    _write_local_package(tmp_path, "dup", 'id = "audio.duck"\nversion = "1.0.0"\n')
    with pytest.raises(ValueError, match="Duplicate component ID"):
        Registry(tmp_path).entries()


def test_static_local_package_applies_without_a_builder(tmp_path):
    from openscissors.components import plan_component
    from openscissors.edit import ComponentEdit

    _write_local_package(
        tmp_path,
        "stamp",
        """
id = "local.stamp"
version = "0.4.0"
title = "Static stamp"
presets = ["default"]
""",
        files={
            "params.py": (
                "from openscissors.timing import Record\n"
                "class Params(Record):\n"
                "    label: str = 'ok'\n"
            ),
            "presets/default.json": json.dumps(
                {
                    "version": 1,
                    "description": "Empty static proposal with metadata.",
                    "metadata": {"note": "static"},
                }
            ),
        },
    )
    registry = Registry(tmp_path)
    detail = registry.describe("local.stamp", ["schema", "presets"])
    assert detail["schema"]["properties"]["label"]["default"] == "ok"
    assert detail["presets"]["default"]["description"].startswith("Empty static")

    project = Project(sequences=[Sequence(id="main")])
    plan = plan_component(
        project,
        tmp_path,
        ComponentEdit(op="component", component="local.stamp", instance="stamp-1"),
        registry,
    )
    assert plan.report["component"] == "local.stamp"
    assert plan.report["metadata"] == {"note": "static"}
    assert plan.project.components[0].id == "stamp-1"
    assert plan.project.components[0].params == {"label": "ok"}


def test_manifest_path_guards_reject_files_outside_the_package(tmp_path):
    base = tmp_path / "outside.py"
    base.write_text("X = 1\n", encoding="utf8")
    package = tmp_path / ".osc/components/escape"
    package.mkdir(parents=True)
    (package / "component.toml").write_text(
        'id = "local.escape"\nversion = "1.0.0"\nparams = "../../outside.py"\n',
        encoding="utf8",
    )
    registry = Registry(tmp_path)
    with pytest.raises(ValueError, match="must stay inside"):
        registry.load_params_class("local.escape")


def test_studio_token_parsers_cover_json_yaml_front_matter_toml_and_markdown():
    assert parse_studio_tokens('{"brand": {"primary": "#112233"}, "count": 2}') == {
        "brand.primary": "#112233",
        "count": 2,
    }
    front = """---
brand:
  primary: "#112233"
  accent: '#ABCDEF'
caption:
  primary_size: 60
  shadow: 1.5
  bold: true
  muted: false
  absent: none
---
# Notes
"""
    assert parse_studio_tokens(front) == {
        "brand.primary": "#112233",
        "brand.accent": "#ABCDEF",
        "caption.primary_size": 60,
        "caption.shadow": 1.5,
        "caption.bold": True,
        "caption.muted": False,
        "caption.absent": None,
    }
    toml = '[brand]\nprimary = "#00AA55"\n\n[caption]\nprimary_font = "DejaVu Sans"\n'
    assert parse_studio_tokens(toml) == {
        "brand.primary": "#00AA55",
        "caption.primary_font": "DejaVu Sans",
    }
    markdown = """# Studio handbook

## Brand
- primary: `#FFAA00`
- accent = "#000000"

## Type
- font: DejaVu Sans
  - secondary: "DejaVu Serif"

Inline prose is ignored.
"""
    assert parse_studio_tokens(markdown) == {
        "brand.primary": "#FFAA00",
        "brand.accent": "#000000",
        "type.font": "DejaVu Sans",
        "type.secondary": "DejaVu Serif",
    }
    assert parse_studio_tokens("   ") == {}
    with pytest.raises(ValueError, match="Invalid STUDIO.md JSON"):
        parse_studio_tokens("{not json")


def test_load_studio_reads_root_file_only(tmp_path):
    assert load_studio(tmp_path) == {}
    (tmp_path / "STUDIO.md").write_text(
        '---\nbrand:\n  primary: "#123456"\n---\n', encoding="utf8"
    )
    assert load_studio(tmp_path) == {"brand.primary": "#123456"}


def test_component_selection_shorthand_and_validation():
    selection = ComponentSelection.model_validate(
        {
            "sequence": "main",
            "voice": "V1",
            "music": "A1",
            "tracks": ["V1"],
            "occurrences": {"obs": 2},
            "range": {"start": 4, "end": 12},
        }
    )
    assert selection.roles == {"voice": "V1", "music": "A1"}
    assert selection.range == FrameRange(start=4, end=12)
    explicit = ComponentSelection.model_validate(
        {"roles": {"voice": "V1"}, "mic": "V2"}
    )
    assert explicit.roles == {"voice": "V1", "mic": "V2"}
    with pytest.raises(ValidationError, match="roles map role names"):
        ComponentSelection.model_validate({"voice": 3})
    with pytest.raises(ValidationError, match="Invalid selection role name"):
        ComponentSelection.model_validate({"roles": {"bad role": "V1"}})
    with pytest.raises(ValidationError, match="Selection track IDs must be unique"):
        ComponentSelection.model_validate({"tracks": ["V1", "V1"]})
    with pytest.raises(ValidationError, match="occurrence indices cannot be negative"):
        ComponentSelection.model_validate({"occurrences": {"o": -1}})


def test_task_hint_and_proposal_validate_deterministically():
    task = TaskRequest(asset="cam", provider="vad")
    assert task.kind == "analysis"
    assert TaskRequest(content_key="sha256:abc").content_key.startswith("sha")
    with pytest.raises(ValidationError, match="content key or asset and provider"):
        TaskRequest()
    hint = InspectionHint(
        kind="fallback",
        reason="missing",
        commands=("observe query",),
        fallback=True,
        range=FrameRange(start=0, end=4),
    )
    proposal = Proposal(tasks=[task], hints=[hint], metadata={"count": 1})
    assert Proposal.model_validate_json(proposal.model_dump_json()) == proposal
    from openscissors.model import OwnedField

    with pytest.raises(ValidationError, match="duplicate generated paths"):
        Proposal(
            generated=(
                OwnedField(path="a/b", value=1),
                OwnedField(path="a/b", value=2),
            )
        )


def test_handle_availability_reports_exact_incoming_and_outgoing_handles():
    example = json.loads(
        (
            Path(__file__).parents[1]
            / "src/openscissors/packages/dissolve/motion/examples/interview.json"
        ).read_text(encoding="utf8")
    )
    project = Project.model_validate(example["project"])
    seq = project.sequence("main")
    video = next(track for track in seq.tracks if track.id == "V1")
    left = video.clips[0]
    right = video.clips[1]
    assert handle_availability(project, seq, left) == {
        "before": 0,
        "after": 36,
        "unbounded": False,
    }
    assert handle_availability(project, seq, right) == {
        "before": 12,
        "after": 24,
        "unbounded": False,
    }


def test_parsers_handles_malformed_manifest_errors(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "component.toml").write_text("id = [", encoding="utf8")
    with pytest.raises(ValueError, match="Invalid TOML"):
        inspect_package(package)
    (package / "component.toml").write_text(
        'id = "bad id"\nversion = "nope"\n', encoding="utf8"
    )
    with pytest.raises(ValueError, match="Invalid component manifest"):
        inspect_package(package)
