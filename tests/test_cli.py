import io
import json

from openscissors.cli import main


def test_project_lifecycle_over_json(tmp_path, capsys, monkeypatch):
    path = tmp_path / "demo.osc.json"

    def call(*args):
        assert main(["-p", str(path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert "items" in call("schema")
    assert call("init", "--fps", "24000/1001") == {"revision": 0}
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                [
                    {
                        "op": "register",
                        "asset": {
                            "id": "a",
                            "path": "a.mp4",
                            "duration": 2,
                            "streams": ["video"],
                        },
                    },
                    {"op": "track", "track": "V", "kind": "video"},
                    {
                        "op": "place",
                        "track": "V",
                        "clip": {"id": "C", "asset": "a", "span": {"start": 0, "end": 20}},
                    },
                ]
            )
        ),
    )
    assert call("apply", "-", "--expected", "0") == {"revision": 1}
    assert call("plan", "--range", "2", "6")["plan"]["video"][0]["source_in"] == "1001/12000"
    assert main(["-p", str(path), "undo", "--expected", "0"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "revision_conflict"
    assert call("undo") == {"revision": 2}
    assert call("show")["assets"] == []
    assert call("redo") == {"revision": 3}
    assert call("show")["assets"][0]["id"] == "a"


def test_invalid_batch_reports_error_without_writing(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    path = tmp_path / "project.osc.json"
    original = path.read_bytes()
    monkeypatch.setattr("sys.stdin", io.StringIO('[{"op":"unknown"}]'))
    assert main(["apply", "-"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "command_failed"
    assert path.read_bytes() == original


def test_delivery_track_commands_are_registered_and_dispatched(tmp_path, capsys, monkeypatch):
    from openscissors import (
        cli,
        delivery,
        desk,
        editorial_cli,
        handoff,
        interchange,
        packaging,
        player,
        workers,
    )

    parser = cli._parser()
    assert parser.parse_args(["interchange", "roundtrip", "edl"]).command == "interchange"
    assert parser.parse_args(["delivery", "verify", "bundle"]).command == "delivery"
    assert parser.parse_args(["worker", "status", "--state-dir", "s", "job"]).command == "worker"
    assert parser.parse_args(["player", "verify", "pkg"]).command == "player"
    assert parser.parse_args(["release", "check"]).command == "release"
    assert parser.parse_args(["handoff", "verify", "bundle"]).command == "handoff"
    assert parser.parse_args(["desk", "--port", "0"]).command == "desk"
    assert parser.parse_args(["moments", "sheet", "out.png"]).command == "moments"
    assert parser.parse_args(["repair", "apply", "--request", "-"]).command == "repair"
    assert parser.parse_args(["typography", "find"]).command == "typography"
    assert parser.parse_args(["render", "out.mp4", "--segment-cache"]).segment_cache is True

    project = tmp_path / "project.osc.json"

    def fake(name):
        def execute(store, args):
            return {"command": name, "project": str(store.path)}

        return execute

    for module, name in (
        (interchange, "interchange"),
        (delivery, "delivery"),
        (workers, "worker"),
        (player, "player"),
        (packaging, "release"),
        (handoff, "handoff"),
        (desk, "desk"),
    ):
        monkeypatch.setattr(module, "execute", fake(name))
    monkeypatch.setattr(
        editorial_cli,
        "execute",
        lambda store, args: {"command": args.command, "project": str(store.path)},
    )

    cases = (
        (["interchange", "roundtrip", "edl"], "interchange"),
        (["delivery", "verify", "bundle"], "delivery"),
        (["worker", "status", "--state-dir", "s", "job"], "worker"),
        (["player", "verify", "pkg"], "player"),
        (["release", "check"], "release"),
        (["handoff", "verify", "bundle"], "handoff"),
        (["desk", "--port", "0"], "desk"),
        (["moments", "sheet", "out.png"], "moments"),
        (["repair", "apply", "--request", "-"], "repair"),
        (["typography", "find"], "typography"),
    )
    for argv, expected in cases:
        assert cli.main(["-p", str(project), *argv]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["command"] == expected
        assert payload["project"] == str(project)
