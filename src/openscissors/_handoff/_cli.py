"""CLI registration and command dispatch for handoff operations."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..delivery import (
    json_text,
)
from ..timing import FrameRange
from ._audit import exchange_loss_audit
from ._bundle import create_handoff_package
from ._constants import POLICIES
from ._manifest import create_handoff_manifest
from ._preflight import preflight_handoff
from ._relink import edit_handoff_project, relink_handoff, reseal_handoff
from ._strict import loads_strict
from ._verify import verify_handoff


def _parse_key_values(items, *, label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"{label} entries must be KEY=VALUE")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"{label} keys must not be empty")
        result[key] = value
    return result




def _load_json_argument(path: Path | None, expected: type):
    if path is None:
        return None
    value = loads_strict(Path(path).read_text(encoding="utf8"))
    if not isinstance(value, expected):
        raise ValueError(f"{path.name} must contain a JSON {expected.__name__}")
    return value




def add_commands(commands) -> None:
    parser = commands.add_parser(
        "handoff",
        help="Create, preflight, verify, relink and reseal portable handoff packages",
    )
    sub = parser.add_subparsers(dest="handoff_action", required=True)

    manifest_cmd = sub.add_parser("manifest", help="Write a portable handoff manifest")
    manifest_cmd.add_argument("output", nargs="?", type=Path)
    manifest_cmd.add_argument("--name")
    manifest_cmd.add_argument("--sequence", default="main")
    manifest_cmd.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    manifest_cmd.add_argument("--policy", action="append", default=[], metavar="ID=include|reference|freeze")
    manifest_cmd.add_argument("--default-policy", default="include", choices=POLICIES)
    manifest_cmd.add_argument("--extra-deps", type=Path, help="JSON list of extra dependencies")
    manifest_cmd.add_argument("--licenses", type=Path, help="JSON license mapping or list")
    manifest_cmd.add_argument("--allow-missing", action="store_true")
    manifest_cmd.add_argument("--overwrite", action="store_true")

    package_cmd = sub.add_parser("package", help="Build a handoff package directory or archive")
    package_cmd.add_argument("output", type=Path)
    package_cmd.add_argument("--name")
    package_cmd.add_argument("--sequence", default="main")
    package_cmd.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    package_cmd.add_argument("--policy", action="append", default=[], metavar="ID=include|reference|freeze")
    package_cmd.add_argument("--default-policy", default="include", choices=POLICIES)
    package_cmd.add_argument("--extra-deps", type=Path, help="JSON list of extra dependencies")
    package_cmd.add_argument("--licenses", type=Path, help="JSON license mapping or list")
    package_cmd.add_argument("--allow-missing", action="store_true")
    package_cmd.add_argument("--allow-non-redistributable", action="store_true")
    package_cmd.add_argument("--no-preview", action="store_true")
    package_cmd.add_argument("--preview-range", nargs=2, metavar=("START", "END"))
    package_cmd.add_argument("--archive", choices=["zip", "tar", "tar.gz", "tgz"])
    package_cmd.add_argument("--overwrite", action="store_true")

    verify_cmd = sub.add_parser("verify", help="Verify handoff package integrity and checksums")
    verify_cmd.add_argument("bundle", type=Path)
    verify_cmd.add_argument("--skip-unlisted", action="store_true")

    preflight_cmd = sub.add_parser("preflight", help="Run an offline preflight on a manifest or bundle")
    preflight_cmd.add_argument("target", type=Path)
    preflight_cmd.add_argument("--root", type=Path)
    preflight_cmd.add_argument("--search-root", action="append", default=[], type=Path)
    preflight_cmd.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    preflight_cmd.add_argument("--no-tools", action="store_true")
    preflight_cmd.add_argument("--strict-engine", action="store_true")

    relink_cmd = sub.add_parser("relink", help="Relink a directory handoff package")
    relink_cmd.add_argument("bundle", type=Path)
    relink_cmd.add_argument("--map", dest="mappings", action="append", default=[], metavar="OLD=NEW")
    relink_cmd.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    relink_cmd.add_argument("--search-root", action="append", default=[], type=Path)
    relink_cmd.add_argument("--no-write", action="store_true")
    relink_cmd.add_argument("--absolute", action="store_true")
    relink_cmd.add_argument("--copy", action="store_true")
    relink_cmd.add_argument("--replace", action="store_true")
    relink_cmd.add_argument("--require-online", action="store_true")

    reseal_cmd = sub.add_parser("reseal", help="Refresh checksums after editing a package project")
    reseal_cmd.add_argument("bundle", type=Path)

    edit_cmd = sub.add_parser("edit", help="Apply a JSON edit batch to a package project and reseal")
    edit_cmd.add_argument("bundle", type=Path)
    edit_cmd.add_argument("file", help="Batch path or - for stdin")
    edit_cmd.add_argument("--expected", type=int)

    audit_cmd = sub.add_parser("audit-exchange", help="Export NLE formats and independently audit loss reports")
    audit_cmd.add_argument("--sequence", default="main")
    audit_cmd.add_argument(
        "--formats", default="edl,fcpxml,otio", help="Comma-separated formats"
    )
    audit_cmd.add_argument("--extensions", action="store_true")




def execute(store, args) -> dict:
    from ..edit import Batch

    action = getattr(args, "handoff_action", None) or getattr(args, "action", None)
    project = store.load()
    root = store.path.parent
    if action in ("manifest", "package"):
        selection = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            selection = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        policies = _parse_key_values(args.policy, label="--policy")
        extra_deps = _load_json_argument(getattr(args, "extra_deps", None), list) or []
        licenses = _load_json_argument(getattr(args, "licenses", None), (dict, list))
        if action == "manifest":
            manifest = create_handoff_manifest(
                project,
                root,
                sequence=args.sequence,
                selection=selection,
                name=args.name,
                policies=policies,
                default_policy=args.default_policy,
                dependencies=extra_deps,
                licenses=licenses,
                allow_missing=args.allow_missing,
                output=args.output,
                overwrite=args.overwrite,
            )
            return {
                "format": manifest["format"],
                "output": str(args.output) if args.output else None,
                "manifest": manifest,
            }
        preview_window = None
        if getattr(args, "preview_range", None):
            seq = project.sequence(args.sequence)
            preview_window = FrameRange(
                start=seq.resolve_time(args.preview_range[0]),
                end=seq.resolve_time(args.preview_range[1]),
            )
        return create_handoff_package(
            project,
            root,
            args.output,
            sequence=args.sequence,
            selection=selection,
            name=args.name,
            policies=policies,
            default_policy=args.default_policy,
            dependencies=extra_deps,
            licenses=licenses,
            preview=not args.no_preview,
            preview_window=preview_window,
            allow_missing=args.allow_missing,
            allow_non_redistributable=args.allow_non_redistributable,
            archive=args.archive,
            overwrite=args.overwrite,
        )
    if action == "verify":
        return verify_handoff(args.bundle, check_unlisted=not args.skip_unlisted)
    if action == "preflight":
        return preflight_handoff(
            args.target,
            root=args.root,
            search_roots=args.search_root,
            resolve=_parse_key_values(args.resolve, label="--resolve"),
            check_tools=not args.no_tools,
            strict_engine=args.strict_engine,
        )
    if action == "relink":
        return relink_handoff(
            args.bundle,
            args.mappings,
            resolve=_parse_key_values(args.resolve, label="--resolve"),
            search_roots=args.search_root,
            write=not args.no_write,
            relative=not args.absolute,
            copy=args.copy,
            replace=args.replace,
            require_online=args.require_online,
        )
    if action == "reseal":
        return reseal_handoff(args.bundle)
    if action == "edit":
        data = sys.stdin.read() if args.file == "-" else Path(args.file).read_bytes()
        operations = Batch.validate_json(data)
        return edit_handoff_project(args.bundle, *operations, expected=args.expected)
    if action == "audit-exchange":
        formats = tuple(part.strip() for part in args.formats.split(",") if part.strip())
        return exchange_loss_audit(
            project,
            sequence=args.sequence,
            formats=formats,
            include_extensions=args.extensions,
        )
    raise ValueError(f"Unknown handoff action: {action}")




def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openscissors.handoff",
        description="Offline handoff preflight, verification and relink without the full CLI",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("target", type=Path)
    pre.add_argument("--root", type=Path)
    pre.add_argument("--search-root", action="append", default=[], type=Path)
    pre.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    pre.add_argument("--no-tools", action="store_true")
    pre.add_argument("--strict-engine", action="store_true")
    ver = sub.add_parser("verify")
    ver.add_argument("bundle", type=Path)
    ver.add_argument("--skip-unlisted", action="store_true")
    res = sub.add_parser("reseal")
    res.add_argument("bundle", type=Path)
    rel = sub.add_parser("relink")
    rel.add_argument("bundle", type=Path)
    rel.add_argument("--map", dest="mappings", action="append", default=[], metavar="OLD=NEW")
    rel.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    rel.add_argument("--search-root", action="append", default=[], type=Path)
    rel.add_argument("--no-write", action="store_true")
    rel.add_argument("--absolute", action="store_true")
    rel.add_argument("--copy", action="store_true")
    rel.add_argument("--replace", action="store_true")
    rel.add_argument("--require-online", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "preflight":
            result = preflight_handoff(
                args.target,
                root=args.root,
                search_roots=args.search_root,
                resolve=_parse_key_values(args.resolve, label="--resolve"),
                check_tools=not args.no_tools,
                strict_engine=args.strict_engine,
            )
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
        if args.action == "verify":
            result = verify_handoff(args.bundle, check_unlisted=not args.skip_unlisted)
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
        if args.action == "reseal":
            sys.stdout.write(json_text(reseal_handoff(args.bundle)))
            return 0
        if args.action == "relink":
            result = relink_handoff(
                args.bundle,
                args.mappings,
                resolve=_parse_key_values(args.resolve, label="--resolve"),
                search_roots=args.search_root,
                write=not args.no_write,
                relative=not args.absolute,
                copy=args.copy,
                replace=args.replace,
                require_online=args.require_online,
            )
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2




if __name__ == "__main__":
    raise SystemExit(main())
