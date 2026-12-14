"""Small JSON interface to the same operations used by Python callers."""

import argparse
import json
import sys
from pathlib import Path

from .edit import Batch, Register
from .media import probe, render
from .model import Project, Sequence
from .plan import plan
from .store import ConflictError, Store
from .timing import FrameRange


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openscissors")
    parser.add_argument("-p", "--project", type=Path, default=Path("project.osc.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create an empty main sequence")
    init.add_argument("--fps", default="30", help="Exact rate such as 30000/1001")
    init.add_argument("--width", type=int, default=1920)
    init.add_argument("--height", type=int, default=1080)
    commands.add_parser("schema", help="Print the JSON Schema for edit batches")
    commands.add_parser("show", help="Print the current project without history")
    ingest = commands.add_parser("import", help="Probe and register a local asset")
    ingest.add_argument("asset_id")
    ingest.add_argument("path", type=Path)
    apply = commands.add_parser("apply", help="Commit an ordered JSON array as one edit")
    apply.add_argument("file", help="Batch path or - for stdin")
    undo = commands.add_parser("undo", help="Revert one batch")
    redo = commands.add_parser("redo", help="Restore one undone batch")
    for cmd in (ingest, apply, undo, redo):
        cmd.add_argument("--expected", type=int, help="Reject stale revisions")
    inspect = commands.add_parser(
        "plan", help="Resolve visible clips and audio without rendering"
    )
    export = commands.add_parser(
        "render", help="Render an MP4 without overwriting an existing file"
    )
    export.add_argument("output", type=Path)
    for cmd in (inspect, export):
        cmd.add_argument("--sequence", default="main")
        cmd.add_argument(
            "--range",
            dest="window",
            type=int,
            nargs=2,
            metavar=("START", "END"),
            help="Half-open range in sequence frames",
        )
    return parser


def _execute(args: argparse.Namespace) -> dict:
    if args.command == "schema":
        return Batch.json_schema()
    store = Store(args.project)
    match args.command:
        case "init":
            seq = Sequence(id="main", fps=args.fps, width=args.width, height=args.height)
            project = store.create(Project(sequences=[seq]))
        case "show":
            return store.load().model_dump(mode="json")
        case "import":
            asset = probe(args.asset_id, args.path)
            project = store.commit(Register(asset=asset), expected=args.expected)
            return {"revision": project.revision, "asset": asset.model_dump(mode="json")}
        case "apply":
            data = sys.stdin.read() if args.file == "-" else Path(args.file).read_bytes()
            project = store.commit(*Batch.validate_json(data), expected=args.expected)
        case "undo":
            project = store.undo(expected=args.expected)
        case "redo":
            project = store.redo(expected=args.expected)
        case "plan" | "render":
            project = store.load()
            window = (
                FrameRange(start=args.window[0], end=args.window[1]) if args.window else None
            )
            if args.command == "plan":
                resolved = plan(project.sequence(args.sequence), window)
                return {"revision": project.revision, "plan": resolved.model_dump(mode="json")}
            resolved = render(
                project, args.sequence, args.output, root=store.path.parent, window=window
            )
            return {
                "revision": project.revision,
                "output": str(args.output),
                "frames": resolved.window.length,
            }
    return {"revision": project.revision}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = _execute(args)
    except (ValueError, OSError) as exc:
        code = "revision_conflict" if isinstance(exc, ConflictError) else "command_failed"
        print(json.dumps({"error": code, "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
