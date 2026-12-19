import asyncio
import json
import sys

import pytest

from openscissors import Project, Sequence
from openscissors.brands import (
    brand_tokens,
    describe_brand,
    list_brands,
    load_brand,
)
from openscissors.components import BUNDLED_PACKAGES, Registry, plan_component
from openscissors.edit import ComponentEdit
from openscissors.skills import get_skill, list_skills, skill_body
from openscissors.store import Store


def test_bundled_workflow_craft_and_task_skills_are_discoverable_and_substantive():
    rows = list_skills()
    names = {row["name"] for row in rows}
    assert {
        "base",
        "interview",
        "promo",
        "music",
        "lecture",
        "research",
        "craft-color",
        "craft-typography",
        "craft-motion",
        "craft-sound",
        "porting-composition",
        "spotting-cue",
        "orchestrating-phrase",
        "revising-locked-cut",
    } <= names
    assert rows[0]["name"] == "base"
    assert {row["kind"] for row in rows} == {"base", "workflow", "craft", "task"}
    assert [row["name"] for row in list_skills("workflow")] == [
        "interview",
        "lecture",
        "music",
        "promo",
        "research",
    ]
    base = get_skill("base")
    assert "revision" in base["body"].lower()
    assert "selection" in base["body"].lower()
    assert "output" in base["body"].lower() or "finish" in base["body"].lower()
    workflows = {row["name"]: get_skill(row["name"]) for row in rows if row["kind"] == "workflow"}
    expected = {
        "interview": ("dialogue.tighten", "audio.duck", "captions.bilingual"),
        "promo": ("rhythm.beat_montage", "motion.ramp", "graphics.opening_title"),
        "music": ("audio.shortening", "captions.lyrics", "audio.mastering"),
        "lecture": ("captions.bilingual", "graphics.chapter_card", "audio.leveling"),
        "research": ("multiview.side_by_side", "graphics.data_counter", "captions.terminology"),
    }
    for name, components in expected.items():
        body = workflows[name]["body"]
        assert workflows[name]["kind"] == "workflow"
        assert "fallback" in body.lower() or "repair" in body.lower()
        for component in components:
            assert component in body, (name, component)
        assert "Typical component order" in body
    assert "trust" in get_skill("porting-composition")["body"].lower()
    assert "frozen" in get_skill("porting-composition")["body"].lower()
    assert "tempo" in get_skill("spotting-cue")["body"].lower()
    assert "articulation" in get_skill("orchestrating-phrase")["body"].lower()
    assert "protected" in get_skill("revising-locked-cut")["body"].lower()
    with pytest.raises(ValueError):
        get_skill("missing")
    with pytest.raises(ValueError):
        get_skill("../base")
    with pytest.raises(ValueError):
        skill_body("base", "workflow")


def test_brand_packs_cover_palette_type_safe_layout_and_audio():
    rows = list_brands()
    assert [row["id"] for row in rows] == ["academic", "broadcast", "cinematic", "editorial"]
    for row in rows:
        detail = describe_brand(row["id"])
        tokens = detail["flat_tokens"]
        for key in (
            "brand.primary",
            "brand.secondary",
            "brand.background",
            "type.font",
            "type.caption_font",
            "safe.caption",
            "layout.title.x",
            "layout.lower_third.panel",
            "audio.target_lufs",
            "audio.music_gain_db",
        ):
            assert key in tokens, (row["id"], key)
        assert detail["token_count"] == len(tokens)
        assert detail["format"] == "openscissors.brand/1"
    assert load_brand("editorial").name == "Editorial"
    with pytest.raises(ValueError, match="Unknown brand pack"):
        load_brand("missing")
    with pytest.raises(ValueError, match="Invalid brand pack name"):
        load_brand("../editorial")


def test_local_brand_override_validation_and_studio_resolution(tmp_path):
    root = tmp_path / "project"
    (root / ".osc" / "brands").mkdir(parents=True)
    custom = {
        "format": "openscissors.brand/1",
        "id": "custom",
        "version": "1.2.0",
        "name": "Custom",
        "tokens": {
            "brand": {"primary": "#101010"},
            "color": {"caption": "#202020"},
            "type": {"font": "DejaVu Sans"},
            "safe": {"caption": 0.09},
            "layout": {"title": {"x": 0.5}},
            "audio": {"target_lufs": -15},
        },
    }
    (root / ".osc" / "brands" / "custom.json").write_text(json.dumps(custom))
    assert [row["id"] for row in list_brands(root)] == [
        "academic",
        "broadcast",
        "cinematic",
        "custom",
        "editorial",
    ]
    assert brand_tokens("custom", root)["brand.primary"] == "#101010"
    assert describe_brand("custom", root)["version"] == "1.2.0"
    broken = {**custom, "id": "broken", "tokens": {"brand": {"primary": "#fff"}}}
    (root / ".osc" / "brands" / "broken.json").write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="must include"):
        load_brand("broken", root)
    (root / ".osc" / "brands" / "broken.json").unlink()
    mismatch = {**custom, "id": "other"}
    (root / ".osc" / "brands" / "mismatch.json").write_text(json.dumps(mismatch))
    with pytest.raises(ValueError, match="must match its file name"):
        load_brand("mismatch", root)


def test_brand_pack_precedence_and_caption_aliases(tmp_path):
    from openscissors.components import load_studio

    (tmp_path / "STUDIO.md").write_text(
        "---\nbrand:\n  pack: editorial\n  primary: \"#ABCDEF\"\n  secondary: \"#123456\"\ncaption:\n  size: 44\n---\n",
        encoding="utf8",
    )
    tokens = load_studio(tmp_path)
    assert "brand.pack" not in tokens
    assert tokens["brand.primary"] == "#ABCDEF"
    assert tokens["brand.secondary"] == "#123456"
    assert tokens["caption.size"] == 44
    assert tokens["audio.target_lufs"] == -16
    assert tokens["layout.lower_third.x"] == 0.07

    # Built-in manifest < preset < brand pack < explicit STUDIO < instance.
    package = tmp_path / ".osc" / "components" / "probe"
    package.mkdir(parents=True)
    (package / "component.toml").write_text(
        'id = "local.tokens"\nversion = "1.0.0"\ntitle = "Probe"\nsummary = ""\n'
        'params = "params.py"\npresets = ["default"]\n'
        'tokens = { color = { caption = "#111111" } }\n',
        encoding="utf8",
    )
    (package / "params.py").write_text(
        "from openscissors.timing import Record\n\nclass Params(Record):\n    pass\n"
    )
    (package / "presets").mkdir()
    (package / "presets" / "default.json").write_text(
        json.dumps({"params": {}, "tokens": {"brand": {"primary": "#222222"}}}),
        encoding="utf8",
    )
    project = Project(sequences=[Sequence(id="main")])
    registry = Registry(tmp_path)
    edit = ComponentEdit(
        op="component",
        component="local.tokens",
        instance="probe",
        preset="default",
        tokens={"brand.primary": "#010203"},
    )
    plan = plan_component(project, tmp_path, edit, registry)
    assert plan.report["tokens"]["caption.primary_color"] == "#010203"
    edit_no_override = ComponentEdit(
        op="component",
        component="local.tokens",
        instance="probe-2",
        preset="default",
    )
    styled = plan_component(project, tmp_path, edit_no_override, registry)
    assert styled.report["tokens"]["caption.primary_color"] == "#ABCDEF"
    assert styled.report["tokens"]["caption.secondary_color"] == "#123456"
    assert styled.report["tokens"]["safe.caption"] == 0.08

    (tmp_path / "STUDIO.md").write_text(
        "---\nbrand:\n  pack: editorial\n---\n", encoding="utf8"
    )
    branded = plan_component(project, tmp_path, edit_no_override, registry)
    assert branded.report["tokens"]["caption.primary_color"] == "#F7F1E5"
    assert branded.report["tokens"]["caption.secondary_color"] == "#E5B567"

    # The real captions component consumes pack colors through caption aliases.
    data = json.loads(
        (BUNDLED_PACKAGES / "captions/bilingual/examples/interview.json").read_text(
            encoding="utf8"
        )
    )
    caption_project = Project.model_validate(data["project"])
    request = data["request"]
    caption_plan = plan_component(
        caption_project,
        tmp_path,
        ComponentEdit(
            op="component",
            component=request["component"],
            instance=request["instance"],
            preset=request["preset"],
            selection=request["selection"],
            inputs=request["inputs"],
        ),
    )
    styles = {style.name: style for style in caption_plan.project.sequence("main").styles}
    assert styles["BilingualPrimary"].color == "#F7F1E5"
    assert styles["BilingualSecondary"].color == "#E5B567"
    assert caption_plan.report["tokens"]["safe.caption"] == 0.08


def test_skills_and_brands_cli_and_mcp_discovery(tmp_path, capsys):
    from openscissors.cli import main

    project_path = tmp_path / "project.osc.json"
    Store(project_path).create(Project(sequences=[Sequence(id="main")]))
    (tmp_path / "STUDIO.md").write_text(
        "---\nbrand:\n  pack: broadcast\n---\n", encoding="utf8"
    )

    assert main(["-p", str(project_path), "skills", "list", "--kind", "workflow"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in listed["skills"]] == [
        "interview",
        "lecture",
        "music",
        "promo",
        "research",
    ]
    assert main(["-p", str(project_path), "skills", "show", "interview"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["kind"] == "workflow" and "# Interview workflow" in shown["body"]
    assert main(["-p", str(project_path), "brands", "list"]) == 0
    brands = json.loads(capsys.readouterr().out)
    assert any(row["id"] == "broadcast" for row in brands["brands"])
    assert main(["-p", str(project_path), "brands", "show", "broadcast"]) == 0
    brand = json.loads(capsys.readouterr().out)
    assert brand["flat_tokens"]["audio.target_lufs"] == -14
    assert main(["-p", str(project_path), "brands", "show", "missing"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "command_failed"


def test_mcp_discovers_skills_and_brands(tmp_path):
    project_path = tmp_path / "project.osc.json"
    Store(project_path).create(Project(sequences=[Sequence(id="main")]))
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(project_path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(
            read, write
        ) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "discover",
                "query",
                "edit",
                "inspect",
                "render",
                "jobs",
            }

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            discovered = await call("discover")
            assert any(row["name"] == "interview" for row in discovered["skills"])
            assert any(row["id"] == "broadcast" for row in discovered["brands"])
            assert discovered["interchange"]["formats"]["fcpxml"] == "1.9"
            assert "zip" in discovered["delivery"]["archives"]
            assert discovered["workers"]["protocol"] == "openscissors.worker-protocol/1"
            assert discovered["player"]["format"] == "openscissors.player/1"
            assert discovered["release"]["format"] == "openscissors.release/1"
            skill_row = await call("discover", skill="promo")
            assert skill_row["skill"]["kind"] == "workflow"
            assert "rhythm.beat_montage" in skill_row["skill"]["body"]
            brand_row = await call("discover", brand="broadcast")
            assert brand_row["brand"]["flat_tokens"]["brand.primary"] == "#FFFFFF"
            both = await call(
                "discover",
                component="dissolve.motion",
                include=["cost"],
                skill="interview",
                brand="editorial",
            )
            assert both["component"]["cost"]["class"] == "local"
            assert both["workflow_skill"]["name"] == "interview"
            assert both["brand_pack"]["id"] == "editorial"
            failed = await session.call_tool("discover", {"skill": "missing"})
            assert failed.isError

    asyncio.run(exercise())
