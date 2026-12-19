import asyncio
import json
import sys

import pytest

from openscissors import Project, Sequence
from openscissors.edit import Lock, Move, apply
from openscissors.store import ConflictError, Store


@pytest.fixture
def store(tmp_path, project):
    path = tmp_path / "cut.osc.json"
    store = Store(path)
    store.create(project)
    return store


def test_three_variants_do_not_touch_active_revision(store):
    active = store.load()
    for index, at in enumerate((6, 9, 12), 1):
        name = f"variant-{index}"
        snapshot = store.create_branch(name)
        assert snapshot == active
        updated = store.branch_commit(
            name, Move(track="V1", clip_id="one", at=at), expected=active.revision
        )
        assert updated.revision == active.revision + 1
        assert updated.sequence("main").tracks[0].clips[0].span.start == at
    # The active revision and its undo stack are untouched.
    assert store.load() == active
    branches = store.branches()
    assert set(branches) == {"variant-1", "variant-2", "variant-3"}
    assert [b.sequence("main").tracks[0].clips[0].span.start for b in branches.values()] == [
        6,
        9,
        12,
    ]
    with pytest.raises(ValueError, match="already exists"):
        store.create_branch("variant-1")
    with pytest.raises(ValueError, match="Unknown branch"):
        store.branch_commit("missing", Lock(track="V1", locked=True))
    with pytest.raises(ConflictError):
        store.branch_commit(
            "variant-1", Lock(track="V1", locked=True), expected=active.revision
        )
    assert store.branch_delete("variant-2") == active.revision
    assert "variant-2" not in store.branches()


def test_promote_publishes_branch_with_undo_history(store):
    active = store.load()
    store.create_branch("candidate")
    candidate = store.branch_commit(
        "candidate", Move(track="V1", clip_id="one", at=20)
    )
    promoted = store.promote("candidate", expected=0, remove=True)
    assert promoted.revision == active.revision + 1
    assert promoted.sequences == candidate.sequences
    assert store.load() == promoted
    assert "candidate" not in store.branches()
    assert store.undo().sequences == active.sequences
    # Promoting an identical branch does not create a new revision.
    store.create_branch("same")
    before = store.load()
    assert store.promote("same") == before
    assert store.load().revision == before.revision


def test_saved_selection_survives_undo_reopen_and_roundtrip(tmp_path, store):
    selection = {
        "id": "intro",
        "span": {"start": 12, "end": 20},
        "label": "Insert",
    }
    updated = store.commit(
        {"op": "select", "selection": selection},
        expected=store.load().revision,
    )
    assert updated.sequence("main").selections[0].id == "intro"
    reopened = Store(store.path)
    assert reopened.load() == updated
    assert reopened.undo().sequence("main").selections == ()
    assert reopened.redo().sequence("main").selections[0].span.length == 8
    removed = reopened.commit({"op": "select", "selection": selection, "remove": True})
    assert removed.sequence("main").selections == ()
    with pytest.raises(ValueError, match="selection"):
        Sequence(
            id="main",
            selections=[selection, {**selection, "label": "duplicate"}],
        )


def test_branch_cli_lifecycle(tmp_path, capsys, monkeypatch, project):
    from openscissors.cli import main

    path = tmp_path / "cut.osc.json"
    store = Store(path)
    store.create(project)
    monkeypatch.chdir(tmp_path)

    def call(*args):
        assert main(["-p", str(path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert call("branch", "create", "look")["branch"] == "look"
    assert call("branch", "list")["branches"] == [{"name": "look", "revision": 0}]
    batch = tmp_path / "batch.json"
    batch.write_text(
        json.dumps([{"op": "move", "track": "V1", "clip_id": "one", "at": 8}])
    )
    applied = call("branch", "apply", "look", str(batch), "--expected", "0")
    assert applied["revision"] == 1
    assert store.load() == project
    shown = call("branch", "show", "look")
    assert shown["sequences"][0]["tracks"][0]["clips"][0]["span"]["start"] == 8
    promoted = call("branch", "promote", "look", "--remove")
    assert promoted["revision"] == 1
    assert store.load().sequence("main").tracks[0].clips[0].span.start == 8
    assert store.branches() == {}


def test_mcp_branch_actions(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    store = Store(tmp_path / "studio2.json")
    store.create(Project(sequences=[Sequence(id="main", width=64, height=48)]))

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(store.path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            op = dict(op="background", color="navy")
            result = await call("edit", action="branch", branch="candidate", operations=[op])
            assert result["branch"] == "candidate" and result["revision"] == 1
            listed = await call("query", kind="branches")
            assert listed["branches"] == [{"name": "candidate", "revision": 1}]
            assert (await call("query"))["revision"] == 0
            detail = await call("query", kind="branches", options={"name": "candidate"})
            assert detail["branch"]["sequences"][0]["background"] == "#000080"
            promoted = await call("edit", action="promote", branch="candidate")
            assert promoted["revision"] == 1
            assert (await call("query"))["sequences"][0]["background"] == "#000080"
            discarded = await call("edit", action="discard", branch="candidate")
            assert discarded["revision"] == 1
            again = await call("edit", action="branch", branch="second", operations=[op])
            assert again["branch"] == "second"

    asyncio.run(exercise())
