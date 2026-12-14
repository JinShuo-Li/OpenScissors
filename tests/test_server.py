import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from openscissors import Project, Sequence
from openscissors.store import Store


def test_real_stdio_session(tmp_path):
    store = Store(tmp_path / "studio.json")
    store.create(Project(sequences=[Sequence(id="main", width=64, height=48)]))

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "openscissors", "-p", str(store.path), "mcp"]
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {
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

            assert "retime" in (await call("discover"))["operations"]
            assert "$defs" in (await call("discover", operation="place"))["operations"]
            assert (await call("query"))["revision"] == 0
            op = dict(op="captions", cues=[dict(span=dict(start=1, end=5), text="OK")])
            assert (await call("edit", operations=[op], expected_revision=0))["revision"] == 1
            assert (
                await session.call_tool("edit", dict(operations=[op], expected_revision=0))
            ).isError
            assert (await session.call_tool("render", dict(output="../bad.mp4"))).isError
            assert (await call("inspect"))["plan"]["window"]["end"] == 5
            job = await call("render", output="out.mp4")
            for _ in range(80):
                state = (await call("jobs", job_id=job["id"]))[job["id"]]
                if state["status"] in ("done", "failed"):
                    break
                await asyncio.sleep(0.1)
            assert state["status"] == "done", state
            assert (tmp_path / "out.mp4").exists()

    asyncio.run(exercise())
