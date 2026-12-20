"""End-to-end MCP and CLI coverage for native scenes, Remotion and scoring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from openscissors import Project, Sequence
from openscissors.scene.schema import Scene, SolidLayer, dump_scene, load_scene
from openscissors.scoring.exercises import build_dry_piano_cue
from openscissors.scoring.models import Score
from openscissors.store import Store


def test_mcp_motion_and_scoring_surfaces(tmp_path: Path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project_path = tmp_path / "project.osc.json"
    Store(project_path).create(
        Project(sequences=[Sequence(id="main", width=64, height=48)])
    )
    scene_path = tmp_path / "scenes" / "title.scene.json"
    dump_scene(
        Scene(
            id="title",
            width=32,
            height=24,
            fps=30,
            duration_in_frames=2,
            layers=(SolidLayer(id="bg", color="#FF0000"),),
        ),
        scene_path,
    )
    score, _ = build_dry_piano_cue()
    (tmp_path / "score.json").write_text(
        json.dumps(score.model_dump(mode="json"), indent=2), encoding="utf8"
    )
    remotion_dir = tmp_path / "remotion-demo"
    remotion_dir.mkdir()
    (remotion_dir / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {
                    "remotion": "4.0.549",
                    "@remotion/cli": "4.0.549",
                }
            }
        ),
        encoding="utf8",
    )
    (remotion_dir / "index.tsx").write_text(
        "export const demo = true;\n", encoding="utf8"
    )

    async def exercise():
        import sys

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

            async def wait(job_id):
                for _ in range(400):
                    state = (await call("jobs", job_id=job_id))[job_id]
                    if state["status"] in ("done", "failed", "cancelled"):
                        return state
                    await asyncio.sleep(0.05)
                raise AssertionError(f"Job did not finish: {job_id}")

            discovered = await call("discover")
            assert discovered["motion"]["scene_schema_version"] == 1
            assert discovered["motion"]["remotion"]["pinned_version"] == "4.0.549"
            assert discovered["motion"]["remotion"]["counts"] == {
                "native": 54,
                "managed": 9,
                "frozen": 5,
                "missing": 5,
                "total": 73,
            }
            assert discovered["scoring"]["instruments"]["entries"] == 161
            assert discovered["scoring"]["instruments"]["gm_programs"] == 128
            assert discovered["scoring"]["instruments"]["gm_drum_kits"] == 8
            assert "dry-piano" in discovered["scoring"]["exercises"]
            assert discovered["scoring"]["one_clock"]["bar9_frame"] == 480
            assert discovered["scoring"]["one_clock"]["bar9_sample"] == 768000
            assert discovered["handoff"]["format"] == "openscissors.handoff/1"
            assert discovered["handoff"]["policies"] == ["include", "reference", "freeze"]

            scenes = await call("query", kind="scenes")
            assert [row["id"] for row in scenes["scenes"]] == ["title"]
            shown = await call(
                "query",
                kind="scenes",
                options={"action": "show", "scene": "title"},
            )
            assert shown["effective_metadata"]["width"] == 32
            assert shown["scene"]["layers"][0]["id"] == "bg"
            meta = await call(
                "query",
                kind="scenes",
                options={
                    "action": "metadata",
                    "scene": "scenes/title.scene.json",
                    "props": {},
                },
            )
            assert meta["metadata"]["layer_paths"]["bg"] == "layers[0]"
            inspected = await call(
                "query",
                kind="scenes",
                options={
                    "action": "inspect",
                    "scene": "title",
                    "path": "layers[0].color",
                },
            )
            assert inspected["value"] == "#FF0000"
            controls = await call(
                "query",
                kind="scenes",
                options={
                    "action": "controls",
                    "scene": "title",
                    "props": {},
                },
            )
            assert controls["scene"] == "scenes/title.scene.json"
            assert controls["scene_path"] == "scenes/title.scene.json"
            assert len(controls["scene_digest"]) == 64
            assert controls["controls"]["schema_version"] == 1
            assert controls["controls"]["layers"][0]["id"] == "bg"
            assert controls["controls"]["layers"][0]["path"] == "layers[0]"
            assert controls["controls"]["layer_paths"]["bg"] == "layers[0]"
            assert controls["effective_metadata"]["width"] == 32
            assert controls["resolved_props"] == {}
            bad_controls = await session.call_tool(
                "query",
                {
                    "kind": "scenes",
                    "options": {
                        "action": "controls",
                        "scene": "../outside.scene.json",
                    },
                },
            )
            assert bad_controls.isError

            dry = await call(
                "edit",
                action="scene_patch",
                scene="scenes/title.scene.json",
                patches={"layers[0].color": "#00FF00"},
                dry_run=True,
            )
            assert dry["changed"] is True
            assert load_scene(scene_path).layers[0].color == "#FF0000"
            patched = await call(
                "edit",
                action="scene_patch",
                scene="scenes/title.scene.json",
                patches={"layers[0].color": "#00FF00"},
                expected_revision=0,
            )
            assert patched["changed"] is True
            assert load_scene(scene_path).layers[0].color == "#00FF00"

            scene_diag = await call(
                "inspect",
                diagnostic="scene",
                options={"scene": "title", "frame": 0},
            )
            assert scene_diag["valid"] is True
            assert scene_diag["frame"]["shape"] == [24, 32, 4]
            assert scene_diag["frame"]["alpha_mean"] == 255.0

            inventory = await call(
                "query",
                kind="remotion",
                options={"action": "inventory", "mode": "native"},
            )
            assert inventory["count"] == 54
            assert inventory["items"]
            static = await call(
                "query",
                kind="remotion",
                options={"action": "inspect", "directory": "remotion-demo"},
            )
            assert static["execution"] == "none"
            assert static["trusted"] is False
            assert static["project"] == "remotion-demo"
            remotion_diag = await call(
                "inspect",
                diagnostic="remotion",
                options={"directory": "remotion-demo"},
            )
            assert remotion_diag["pinned_version"] == "4.0.549"
            assert remotion_diag["project_execution"] == "none"
            assert remotion_diag["trusted"] is False

            score_summary = await call("query", kind="score")
            assert score_summary["score"]["id"] == "exercise-dry-piano"
            assert score_summary["score"]["bars"] == 1
            assert score_summary["performance"]["mapped_notes"] > 0
            note_rows = await call(
                "query",
                kind="score",
                options={
                    "action": "notes",
                    "exercise": "dry-piano",
                    "voice": "piano",
                    "bar": 1,
                },
            )
            assert note_rows["count"] == 7
            one_clock = await call(
                "query",
                kind="score",
                options={"action": "clock", "exercise": "one-clock", "bar": 9},
            )
            assert one_clock["query"]["start_frame"] == 480
            assert one_clock["query"]["start_sample"] == 768000
            edit_view = await call(
                "query",
                kind="score",
                options={"action": "edit_view", "exercise": "dry-piano"},
            )
            assert edit_view["view"]["format"] == "openscissors.scoring.edit_view/1"
            assert edit_view["view"]["piano_roll"]
            assert edit_view["view"]["notation"]
            plan = await call(
                "query",
                kind="score",
                options={"action": "render_plan", "exercise": "dry-piano"},
            )
            assert plan["summary"]["events"] > 0
            assert plan["summary"]["instruments"][0]["engine"] == "builtin"
            assert "plan" not in plan
            full_plan = await call(
                "query",
                kind="score",
                options={
                    "action": "render_plan",
                    "exercise": "dry-piano",
                    "include_plan": True,
                },
            )
            assert full_plan["plan"]["format"] == "openscissors.scoring.render_plan/1"
            file_score = await call(
                "query",
                kind="score",
                options={"action": "summary", "score": "score.json"},
            )
            assert file_score["source"] == {"kind": "score", "score": "score.json"}
            assert file_score["score"]["id"] == "exercise-dry-piano"

            instruments = await call("query", kind="instruments")
            assert instruments["summary"]["entries"] == 161
            assert instruments["count"] == 161
            piano = await call(
                "query",
                kind="instruments",
                options={"instrument": "osc.piano"},
            )
            assert piano["instrument"]["id"] == "osc.piano"
            assert piano["preview"]["instrument"] == "osc.piano"
            coverage = await call(
                "query",
                kind="instruments",
                options={"coverage": True},
            )
            assert coverage["coverage"]["program_semantic_coverage"] == 128
            assert coverage["coverage"]["kits_declared"] == 8
            auditions = await call(
                "query",
                kind="instruments",
                options={
                    "action": "auditions",
                    "requested": ["gm.program.0", "osc.piano"],
                },
            )
            assert auditions["revision"] == coverage["revision"]
            assert auditions["format"] == "openscissors.scoring.audition_inventory/1"
            assert sum(len(auditions[key]) for key in ("factory", "installed", "missing")) >= 1

            score_patch_plan = await call(
                "edit",
                action="score_patch",
                score="score.json",
                patches={"voices[0].notes[0].velocity": 111},
                dry_run=True,
            )
            assert score_patch_plan["changed"] is True
            assert Score.model_validate_json(
                (tmp_path / "score.json").read_text(encoding="utf8")
            ).voices[0].notes[0].velocity == 72
            score_patch = await call(
                "edit",
                action="score_patch",
                score="score.json",
                patches={"voices[0].notes[0].velocity": 111},
            )
            assert score_patch["changed"] is True
            assert Score.model_validate_json(
                (tmp_path / "score.json").read_text(encoding="utf8")
            ).voices[0].notes[0].velocity == 111
            updated_note = await call(
                "query",
                kind="score",
                options={
                    "action": "notes",
                    "score": "score.json",
                    "note": "p-c4",
                },
            )
            assert updated_note["notes"][0]["velocity"] == 111
            bad_patch = await session.call_tool(
                "edit",
                {
                    "action": "score_patch",
                    "score": "score.json",
                    "patches": {"voices[0].notes[0].missing": 1},
                },
            )
            assert bad_patch.isError

            score_diag = await call(
                "inspect",
                diagnostic="score",
                options={"exercise": "dry-piano"},
            )
            assert score_diag["valid"] is True
            assert score_diag["plan"]["events"] > 0
            assert isinstance(score_diag["diagnostics"], list)

            escape = await session.call_tool(
                "inspect",
                {
                    "diagnostic": "scene",
                    "options": {"scene": "../outside.scene.json"},
                },
            )
            assert escape.isError
            untrusted = await session.call_tool(
                "render",
                {
                    "kind": "remotion",
                    "source": "remotion-demo",
                    "output": "untrusted.mov",
                    "options": {"composition": "Main"},
                },
            )
            assert untrusted.isError
            assert not (tmp_path / "untrusted.mov").exists()

            still_job = await call(
                "render",
                kind="scene",
                source="scenes/title.scene.json",
                output="still.png",
                options={"format": "still", "frame": 0},
            )
            still_state = await wait(still_job["id"])
            assert still_state["status"] == "done", still_state
            assert still_state["kind"] == "still"
            assert (tmp_path / "still.png").is_file()
            assert still_state["bytes"] > 0

            cue = await call("query", kind="score", options={"style": "ambient", "style_bars": 2})
            assert cue["score"]["bars"] == 2
            assert cue["source"]["bpm"] == 60
            for mode, options in [
                ("sfx", {"effect": "click"}),
                ("score", {"style": "documentary", "style_bars": 1, "bpm": 120}),
            ]:
                job = await call("render", kind=mode, output=f"{mode}.wav", options=options)
                state = await wait(job["id"])
                assert state["status"] == "done", state
                assert (tmp_path / f"{mode}.wav").read_bytes()[:4] == b"RIFF"

            bounce_job = await call(
                "render",
                kind="score",
                output="bounce.wav",
                options={"exercise": "dry-piano"},
            )
            bounce_state = await wait(bounce_job["id"])
            assert bounce_state["status"] == "done", bounce_state
            assert bounce_state["kind"] == "score"
            assert bounce_state["format"] == "wav"
            assert len(bounce_state["checksum"]) == 64
            assert (tmp_path / "bounce.wav").is_file()

            delivery_job = await call(
                "render",
                kind="score",
                output="delivery",
                options={"exercise": "dry-piano", "delivery": True},
            )
            delivery_state = await wait(delivery_job["id"])
            assert delivery_state["status"] == "done", delivery_state
            assert delivery_state["kind"] == "score_delivery"
            assert (tmp_path / "delivery" / "master.wav").is_file()
            manifest_name = delivery_state["report"]["manifest_file"]
            assert (tmp_path / "delivery" / manifest_name).is_file()

    asyncio.run(exercise())


def test_top_level_cli_dispatches_scoring(tmp_path: Path, capsys):
    from openscissors import cli

    project_path = tmp_path / "project.osc.json"
    Store(project_path).create(
        Project(sequences=[Sequence(id="main", width=64, height=48)])
    )
    assert (
        cli.main(["-p", str(project_path), "scoring", "exercises", "list"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "exercises"
    assert set(payload["exercises"]) == {
        "dry-piano",
        "string-phrase",
        "drum-pattern",
        "click",
        "loop-bars",
    }
