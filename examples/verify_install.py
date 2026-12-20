#!/usr/bin/env python3
"""Verify a clean OpenScissors install from a built or supplied wheel.

The script builds the deterministic stdlib wheel (unless ``--wheel`` is given),
installs it into a fresh virtual environment outside the source tree, and
exercises the installed CLI, packaged assets, MCP stdio server, media
diagnostics and a short synthetic render. It prints one deterministic JSON
report to stdout and exits non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SOURCE_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = SOURCE_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from openscissors import packaging  # noqa: E402

EXPECTED_TOOLS = sorted(
    ["discover", "query", "edit", "inspect", "render", "jobs"]
)
OUTPUT_LIMIT = 4000


def _truncate(text: str, limit: int = OUTPUT_LIMIT) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit // 2] + "\n...[truncated]...\n" + text[-(limit // 2) :]


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
        env.pop(key, None)
    env["PYTHONNOUSERSITE"] = "1"
    if extra:
        env.update(extra)
    return env


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 240.0,
) -> dict[str, Any]:
    rendered = [str(part) for part in command]
    try:
        completed = subprocess.run(
            rendered,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "command": rendered,
            "returncode": None,
            "stdout": _truncate(exc.stdout or ""),
            "stderr": _truncate(f"Timed out after {timeout}s"),
        }
    except OSError as exc:
        return {
            "command": rendered,
            "returncode": None,
            "stdout": "",
            "stderr": _truncate(str(exc)),
        }
    return {
        "command": rendered,
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": _truncate(completed.stderr),
    }


def _result_summary(result: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "command": result.get("command"),
        "returncode": result.get("returncode"),
    }
    if result.get("returncode") != 0:
        summary["stdout"] = result.get("stdout", "")
        summary["stderr"] = result.get("stderr", "")
    return summary


def _parse_json_output(result: dict[str, Any]) -> tuple[Any, str | None]:
    if result["returncode"] != 0:
        return None, f"exit code {result['returncode']}: {result['stderr']}"
    try:
        return json.loads(result["stdout"]), None
    except json.JSONDecodeError as exc:
        return None, f"non-JSON output: {exc}"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_executable(venv_dir: Path, name: str) -> Path:
    folder = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    return venv_dir / folder / f"{name}{suffix}"


def _venv_inline(
    python: str,
    script: str,
    *,
    args: list[str] | None = None,
    cwd: Path | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    command = [python, "-I", "-c", script, *(args or [])]
    return _run(command, cwd=cwd, env=_clean_env(), timeout=timeout)


def _build_or_locate_wheel(
    args: argparse.Namespace, work_dir: Path
) -> tuple[Path | None, dict[str, Any]]:
    if args.wheel is not None:
        supplied = Path(args.wheel).resolve()
        info: dict[str, Any] = {
            "built": False,
            "method": "supplied",
            "path": str(supplied),
            "ok": supplied.is_file() and supplied.suffix.lower() == ".whl",
        }
        if info["ok"]:
            info["sha256"] = _sha256_file(supplied)
            info["bytes"] = supplied.stat().st_size
        else:
            info["error"] = "Supplied --wheel must be an existing .whl file"
            return None, info
        return supplied, info
    dist = work_dir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    try:
        report = packaging.build_wheel(
            dist,
            source=SOURCE_ROOT,
            overwrite=True,
        )
    except Exception as exc:
        return None, {
            "built": False,
            "method": "stdlib",
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    wheel_path = Path(report["output"]).resolve()
    return wheel_path, {
        "built": True,
        "method": report.get("method", "stdlib"),
        "path": str(wheel_path),
        "version": report.get("version"),
        "sha256": report.get("sha256"),
        "bytes": wheel_path.stat().st_size,
        "ok": wheel_path.is_file(),
    }


def _install_venv(
    wheel_path: Path, venv_dir: Path
) -> tuple[Path | None, dict[str, Any]]:
    uv = shutil.which("uv")
    if uv:
        env = _clean_env({"UV_PYTHON_DOWNLOADS": "never", "UV_NO_PROGRESS": "1"})
        create = _run(
            [uv, "venv", "--python", sys.executable, str(venv_dir)],
            env=env,
            timeout=240.0,
        )
        venv_python = _venv_python(venv_dir)
        if create["returncode"] == 0 and venv_python.is_file():
            install = _run(
                [
                    uv,
                    "pip",
                    "install",
                    "--python",
                    str(venv_python),
                    "--no-progress",
                    str(wheel_path),
                ],
                env=env,
                timeout=600.0,
            )
            return (
                venv_python if install["returncode"] == 0 else None,
                {
                    "tool": "uv",
                    "uv_version": _command_version([uv, "--version"]),
                    "create": _result_summary(create),
                    "install": _result_summary(install),
                    "ok": install["returncode"] == 0,
                },
            )
        fallback_create = create
    else:
        fallback_create = None
    create = _run(
        [sys.executable, "-m", "venv", str(venv_dir)],
        env=_clean_env(),
        timeout=240.0,
    )
    venv_python = _venv_python(venv_dir)
    if create["returncode"] != 0 or not venv_python.is_file():
        return None, {
            "tool": "pip",
            "create": _result_summary(create),
            "install": None,
            "uv_attempt": _result_summary(fallback_create) if fallback_create else None,
            "ok": False,
            "error": "Fresh virtual environment creation failed; install uv or ensure python -m venv works",
        }
    install = _run(
        [
            str(venv_python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            str(wheel_path),
        ],
        env=_clean_env(),
        timeout=600.0,
    )
    return (
        venv_python if install["returncode"] == 0 else None,
        {
            "tool": "pip",
            "create": _result_summary(create),
            "install": _result_summary(install),
            "uv_attempt": _result_summary(fallback_create) if fallback_create else None,
            "ok": install["returncode"] == 0,
        },
    )


def _command_version(command: list[str]) -> str | None:
    result = _run(command, env=_clean_env(), timeout=30.0)
    if result["returncode"] != 0:
        return None
    lines = result["stdout"].splitlines() or result["stderr"].splitlines()
    return lines[0].strip() if lines else None


def _package_provenance(python: str) -> tuple[dict[str, Any] | None, str | None]:
    script = """\
import importlib.metadata
import importlib.util
import json
import pathlib
import sys

spec = importlib.util.find_spec("openscissors")
if spec is None or not spec.origin:
    raise SystemExit("openscissors package is not importable")
origin = pathlib.Path(spec.origin).resolve()
distribution = importlib.metadata.distribution("openscissors")
print(json.dumps({
    "origin": str(origin),
    "package_dir": str(origin.parent),
    "distribution_version": distribution.version,
    "location": str(pathlib.Path(distribution.locate_file("")).resolve()),
    "python": sys.executable,
    "prefix": sys.prefix,
}, sort_keys=True))
"""
    result = _venv_inline(python, script)
    payload, error = _parse_json_output(result)
    if error is not None:
        return None, error
    return payload, None


def _packaged_assets(python: str) -> tuple[dict[str, Any] | None, str | None]:
    script = f"""\
import importlib.util
import json
import pathlib

expected = {json.dumps({
    "brands": packaging.DEFAULT_BRAND_COUNT,
    "skills": packaging.DEFAULT_SKILL_COUNT,
    "packages": packaging.DEFAULT_PACKAGE_COUNT,
    "brand_ids": sorted(packaging.REQUIRED_BRAND_IDS),
    "required_files": sorted(
        [
            *packaging.REQUIRED_HTML,
            *["starter/" + name for name in packaging.REQUIRED_STARTER_FILES],
            *packaging.REQUIRED_PACKAGE_ASSETS,
        ]
    ),
})}
spec = importlib.util.find_spec("openscissors")
if spec is None or not spec.origin:
    raise SystemExit("openscissors package is not importable")
root = pathlib.Path(spec.origin).resolve().parent
missing = [item for item in expected["required_files"] if not (root / item).is_file()]
brands = sorted(path.stem for path in (root / "brands").glob("*.json")) if (root / "brands").is_dir() else []
skills = sorted(path.name for path in (root / "skills").glob("*.md")) if (root / "skills").is_dir() else []
packages = sorted(
    path.relative_to(root / "packages").as_posix()
    for path in (root / "packages").glob("*/*")
    if path.is_dir()
) if (root / "packages").is_dir() else []
incomplete = []
for relative in packages:
    directory = root / "packages" / relative
    requirements = ["component.toml", "params.py", "build.py", "SKILL.md"]
    absent = [name for name in requirements if not (directory / name).is_file()]
    if absent or not list((directory / "presets").glob("*.json")) or not list((directory / "examples").glob("*.json")):
        incomplete.append(relative)
json_errors = []
for pattern in ("brands/*.json", "starter/*.json", "scene/remotion_inventory.json"):
    for path in sorted(root.glob(pattern)):
        try:
            json.loads(path.read_text(encoding="utf8"))
        except Exception as exc:
            json_errors.append(f"{{path.relative_to(root)}}: {{exc}}")
missing_brands = [item for item in expected["brand_ids"] if item not in brands]
print(json.dumps({{
    "package_dir": str(root),
    "missing": missing,
    "missing_brands": missing_brands,
    "brands": brands,
    "skill_count": len(skills),
    "package_count": len(packages),
    "incomplete_packages": incomplete,
    "json_errors": json_errors,
    "expected": expected,
}}, sort_keys=True))
"""
    result = _venv_inline(python, script)
    payload, error = _parse_json_output(result)
    if error is not None:
        return None, error
    return payload, None


def _ffmpeg_diagnostics() -> dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    ffmpeg_version = None
    ffprobe_version = None
    details: dict[str, Any] = {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
    }
    if ffmpeg:
        result = _run([ffmpeg, "-hide_banner", "-version"], timeout=30.0)
        lines = result["stdout"].splitlines()
        if result["returncode"] == 0 and lines:
            ffmpeg_version = lines[0].strip()
        details["ffmpeg_returncode"] = result["returncode"]
        details["ffmpeg_stderr"] = result["stderr"]
    if ffprobe:
        result = _run([ffprobe, "-hide_banner", "-version"], timeout=30.0)
        lines = result["stdout"].splitlines()
        if result["returncode"] == 0 and lines:
            ffprobe_version = lines[0].strip()
        details["ffprobe_returncode"] = result["returncode"]
        details["ffprobe_stderr"] = result["stderr"]
    details["ffmpeg_version"] = ffmpeg_version
    details["ffprobe_version"] = ffprobe_version
    details["ok"] = bool(ffmpeg and ffprobe and ffmpeg_version and ffprobe_version)
    if not details["ok"]:
        details["error"] = "ffmpeg and ffprobe executables with runnable -version are required"
    return details


def _font_candidates() -> dict[str, Any]:
    info: dict[str, Any] = {"fc_list": None, "directories": []}
    candidates: list[str] = []
    fc_list = shutil.which("fc-list")
    if fc_list:
        result = _run([fc_list, ":", "file", "family"], timeout=30.0)
        if result["returncode"] == 0:
            lines = [line for line in result["stdout"].splitlines() if line.strip()]
            info["fc_list"] = {"path": fc_list, "count": len(lines)}
            for line in lines:
                path_part = line.split(":", 1)[0].strip()
                if path_part and Path(path_part).is_file():
                    candidates.append(path_part)
        else:
            info["fc_list"] = {"path": fc_list, "count": 0, "error": result["stderr"]}
    directories = [
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        str(Path.home() / ".fonts"),
        str(Path.home() / ".local" / "share" / "fonts"),
        "/Library/Fonts",
        "/System/Library/Fonts",
        str(Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"),
    ]
    found_dirs: list[dict[str, Any]] = []
    for directory in directories:
        path = Path(directory)
        if not path.is_dir():
            continue
        fonts = sorted(
            item
            for item in path.rglob("*")
            if item.is_file() and item.suffix.lower() in {".ttf", ".otf", ".ttc"}
        )
        if fonts:
            found_dirs.append({"path": str(path), "count": len(fonts)})
            candidates.extend(str(item) for item in fonts[:20])
    info["directories"] = found_dirs
    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        resolved = str(Path(candidate).resolve())
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    info["candidate_count"] = len(unique)
    return {"info": info, "candidates": unique}


def _font_diagnostics(python: str) -> dict[str, Any]:
    scan = _font_candidates()
    info = scan["info"]
    candidates = scan["candidates"]
    details: dict[str, Any] = {"scan": info, "loaded": None}
    if not candidates:
        details["ok"] = False
        details["error"] = "No system font files were discovered"
        return details
    script = """\
import json
import sys
from PIL import ImageFont

loaded = None
errors = []
for path in sys.argv[1:]:
    try:
        font = ImageFont.truetype(path, 16)
    except Exception as exc:
        errors.append(f"{path}: {exc}")
        continue
    family, style = font.getname()
    loaded = {"path": path, "family": family, "style": style}
    break
print(json.dumps({"loaded": loaded, "errors": errors[:5]}, sort_keys=True))
"""
    result = _venv_inline(python, script, args=candidates[:5], timeout=60.0)
    payload, error = _parse_json_output(result)
    if error is not None:
        details["ok"] = False
        details["error"] = error
        return details
    details["loaded"] = payload["loaded"]
    details["load_errors"] = payload["errors"]
    details["ok"] = payload["loaded"] is not None
    if not details["ok"]:
        details["error"] = "Pillow could not load any discovered system font"
    return details


def _extract_json_cli(
    cli: str, args: list[str], *, cwd: Path | None = None
) -> tuple[Any, dict[str, Any], str | None]:
    result = _run([cli, *args], cwd=cwd, env=_clean_env(), timeout=120.0)
    payload, error = _parse_json_output(result)
    return payload, result, error


def _cli_checks(cli: str, project_dir: Path, report_checks: list[dict[str, Any]]) -> None:
    help_result = _run([cli, "--help"], env=_clean_env(), timeout=60.0)
    required_commands = [
        "init",
        "import",
        "apply",
        "render",
        "mcp",
        "skills",
        "brands",
        "components",
        "release",
    ]
    missing_commands = [
        name for name in required_commands if name not in help_result["stdout"]
    ]
    report_checks.append(
        {
            "name": "cli_help",
            "ok": help_result["returncode"] == 0 and not missing_commands,
            "missing_commands": missing_commands,
            "stderr": help_result["stderr"] if help_result["returncode"] != 0 else "",
        }
    )

    schema_payload, schema_result, schema_error = _extract_json_cli(cli, ["schema"])
    if schema_error is not None:
        report_checks.append(
            {"name": "cli_schema", "ok": False, "error": schema_error}
        )
    else:
        schema_ok = (
            isinstance(schema_payload, dict)
            and isinstance(schema_payload.get("$defs"), dict)
            and schema_payload["$defs"]
            and schema_payload.get("type") == "array"
        )
        report_checks.append(
            {
                "name": "cli_schema",
                "ok": schema_ok,
                "definitions": len(schema_payload.get("$defs", {}))
                if isinstance(schema_payload, dict)
                else 0,
                "bytes": len(schema_result["stdout"]),
            }
        )

    skills_payload, _, skills_error = _extract_json_cli(cli, ["skills", "list"])
    skills = skills_payload.get("skills", []) if isinstance(skills_payload, dict) else []
    report_checks.append(
        {
            "name": "cli_skills",
            "ok": skills_error is None
            and len(skills) >= packaging.DEFAULT_SKILL_COUNT
            and all(isinstance(item, dict) and item.get("name") for item in skills),
            "count": len(skills) if isinstance(skills, list) else 0,
            "error": skills_error,
        }
    )

    brands_payload, _, brands_error = _extract_json_cli(cli, ["brands", "list"])
    brands = brands_payload.get("brands", []) if isinstance(brands_payload, dict) else []
    brand_ids = sorted(
        item.get("id") for item in brands if isinstance(item, dict) and item.get("id")
    )
    report_checks.append(
        {
            "name": "cli_brands",
            "ok": brands_error is None
            and set(packaging.REQUIRED_BRAND_IDS) <= set(brand_ids),
            "ids": brand_ids,
            "error": brands_error,
        }
    )

    components_payload, _, components_error = _extract_json_cli(
        cli, ["components", "list"], cwd=project_dir
    )
    components = (
        components_payload.get("components", [])
        if isinstance(components_payload, dict)
        else []
    )
    report_checks.append(
        {
            "name": "cli_components",
            "ok": components_error is None
            and len(components) >= packaging.DEFAULT_PACKAGE_COUNT
            and all(isinstance(item, dict) and item.get("id") for item in components),
            "count": len(components) if isinstance(components, list) else 0,
            "error": components_error,
        }
    )


def _synthetic_source(ffmpeg: str, project_dir: Path) -> tuple[Path | None, dict[str, Any]]:
    source = project_dir / "source.mp4"
    result = _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x48:rate=24:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ],
        env=_clean_env(),
        timeout=120.0,
    )
    return (
        source if result["returncode"] == 0 and source.is_file() else None,
        result,
    )


def _render_checks(
    cli: str,
    ffmpeg: str | None,
    ffprobe: str | None,
    project_dir: Path,
    report_checks: list[dict[str, Any]],
) -> None:
    render_details: dict[str, Any] = {"steps": []}
    project_path = project_dir / "project.osc.json"
    source_path: Path | None = None
    if not ffmpeg:
        report_checks.append(
            {
                "name": "render_workflow",
                "ok": False,
                "error": "ffmpeg is unavailable; cannot generate a synthetic source",
            }
        )
        report_checks.append(
            {
                "name": "render_probe",
                "ok": False,
                "error": "ffmpeg/ffprobe is unavailable",
            }
        )
        return
    source_path, source_result = _synthetic_source(ffmpeg, project_dir)
    render_details["steps"].append({"step": "synthetic_source", **source_result})
    if source_path is None:
        report_checks.append(
            {
                "name": "render_workflow",
                "ok": False,
                "error": "Synthetic source generation failed",
                "details": render_details,
            }
        )
        report_checks.append(
            {
                "name": "render_probe",
                "ok": False,
                "error": "Synthetic source was not generated",
            }
        )
        return

    commands: list[tuple[str, list[str]]] = [
        (
            "init",
            [
                cli,
                "-p",
                str(project_path),
                "init",
                "--fps",
                "24",
                "--width",
                "64",
                "--height",
                "48",
            ],
        ),
        (
            "import",
            [
                cli,
                "-p",
                str(project_path),
                "import",
                "clip",
                str(source_path),
            ],
        ),
    ]
    batch = [
        {"op": "track", "track": "V1", "kind": "video"},
        {"op": "track", "track": "A1", "kind": "audio"},
        {
            "op": "place",
            "track": "V1",
            "clip": {
                "id": "video",
                "asset": "clip",
                "span": {"start": 0, "end": 24},
            },
        },
        {
            "op": "place",
            "track": "A1",
            "clip": {
                "id": "audio",
                "asset": "clip",
                "span": {"start": 0, "end": 24},
            },
        },
    ]
    batch_path = project_dir / "batch.json"
    batch_path.write_text(
        json.dumps(batch, indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
    commands.append(
        (
            "apply",
            [cli, "-p", str(project_path), "apply", str(batch_path)],
        )
    )
    output_path = project_dir / "out.mp4"
    commands.append(
        (
            "render",
            [cli, "-p", str(project_path), "render", str(output_path)],
        )
    )
    commands.append(
        (
            "show",
            [cli, "-p", str(project_path), "show"],
        )
    )
    parsed: dict[str, Any] = {}
    workflow_ok = True
    workflow_error = None
    for label, command in commands:
        result = _run(command, cwd=project_dir, env=_clean_env(), timeout=240.0)
        render_details["steps"].append({"step": label, **result})
        payload, error = _parse_json_output(result)
        if error is not None:
            workflow_ok = False
            workflow_error = f"{label}: {error}"
            break
        parsed[label] = payload
    show_ok = False
    if workflow_ok:
        render_payload = parsed.get("render", {})
        show_payload = parsed.get("show", {})
        sequences = show_payload.get("sequences", [])
        tracks = sequences[0].get("tracks", []) if sequences else []
        clip_ids = sorted(
            clip.get("id")
            for track in tracks
            for clip in track.get("clips", [])
            if isinstance(clip, dict)
        )
        assets = show_payload.get("assets", [])
        asset_ids = sorted(
            asset.get("id") for asset in assets if isinstance(asset, dict)
        )
        show_ok = (
            show_payload.get("revision") == 2
            and sorted(track.get("id") for track in tracks) == ["A1", "V1"]
            and clip_ids == ["audio", "video"]
            and asset_ids == ["clip"]
        )
        workflow_ok = (
            output_path.is_file()
            and output_path.stat().st_size > 0
            and render_payload.get("frames") == 24
            and render_payload.get("revision") == 2
            and show_ok
        )
        if not workflow_ok:
            workflow_error = (
                "render/reopen did not preserve revision 2, 24 frames, "
                "V1/A1 clips and the imported asset"
            )
    report_checks.append(
        {
            "name": "render_workflow",
            "ok": workflow_ok,
            "error": workflow_error,
            "render": parsed.get("render"),
            "reopened": show_ok,
            "output_bytes": output_path.stat().st_size if output_path.is_file() else 0,
        }
    )

    probe_details: dict[str, Any] = {"output": str(output_path)}
    probe_ok = False
    if ffprobe and output_path.is_file():
        result = _run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,nb_read_frames,channels"
                ":format=duration,size",
                "-count_frames",
                "-print_format",
                "json",
                str(output_path),
            ],
            env=_clean_env(),
            timeout=120.0,
        )
        payload, error = _parse_json_output(result)
        if error is not None:
            probe_details["error"] = error
        else:
            streams = payload.get("streams", [])
            video = next(
                (item for item in streams if item.get("codec_type") == "video"), None
            )
            audio = next(
                (item for item in streams if item.get("codec_type") == "audio"), None
            )
            probe_details["video"] = video
            probe_details["audio"] = audio
            probe_details["format"] = payload.get("format")
            probe_ok = (
                video is not None
                and audio is not None
                and int(video.get("width", 0)) == 64
                and int(video.get("height", 0)) == 48
                and int(video.get("nb_read_frames", 0)) == 24
            )
            if not probe_ok:
                probe_details["error"] = (
                    "Expected 64x48 video with 24 decoded frames and an audio stream"
                )
    else:
        probe_details["error"] = "ffprobe is unavailable or output MP4 was not created"
    report_checks.append(
        {"name": "render_probe", "ok": probe_ok, **probe_details}
    )


def _mcp_check(
    python: str, project_dir: Path, report_checks: list[dict[str, Any]]
) -> None:
    script = """\
import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "openscissors", "-p", "project.osc.json", "mcp"],
        env=dict(os.environ),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        initialized = await session.initialize()
        tools = await session.list_tools()
        server = getattr(initialized, "serverInfo", None)
        print(json.dumps({
            "server": getattr(server, "name", None),
            "protocol": getattr(initialized, "protocolVersion", None),
            "tools": sorted(tool.name for tool in tools.tools),
        }, sort_keys=True))


asyncio.run(main())
"""
    result = _venv_inline(
        python,
        script,
        cwd=project_dir,
        timeout=90.0,
    )
    payload, error = _parse_json_output(result)
    if error is not None:
        report_checks.append(
            {
                "name": "mcp_stdio",
                "ok": False,
                "error": error,
                "stderr": result["stderr"],
            }
        )
        return
    tools = payload.get("tools", [])
    result_entry: dict[str, Any] = {
        "name": "mcp_stdio",
        "ok": tools == EXPECTED_TOOLS,
        "server": payload.get("server"),
        "protocol": payload.get("protocol"),
        "tools": tools,
    }
    if tools != EXPECTED_TOOLS:
        result_entry["error"] = "Expected exactly the six OpenScissors MCP tools"
    report_checks.append(result_entry)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wheel",
        type=Path,
        help="Verify this already-built wheel instead of building a fresh one",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="Empty scratch directory outside the source tree (kept after the run)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Keep the temporary work directory when --work-dir is omitted",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Also write the JSON report to this path",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    temporary = args.work_dir is None
    if args.work_dir is not None:
        work_dir = args.work_dir.resolve()
        if work_dir == SOURCE_ROOT or SOURCE_ROOT in work_dir.parents:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "--work-dir must be outside the source tree",
                    },
                    sort_keys=True,
                )
            )
            return 2
        if work_dir.exists() and any(work_dir.iterdir()):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "--work-dir must be empty or absent",
                        "work_dir": str(work_dir),
                    },
                    sort_keys=True,
                )
            )
            return 2
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        work_dir = Path(tempfile.mkdtemp(prefix="osc-verify-install-")).resolve()

    checks: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "schema_version": 1,
        "source_root": str(SOURCE_ROOT),
        "work_dir": str(work_dir),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "versions": {
            "python": platform.python_version(),
            "openscissors": None,
            "ffmpeg": None,
            "ffprobe": None,
            "node": None,
        },
    }
    try:
        wheel_path, wheel_info = _build_or_locate_wheel(args, work_dir)
        report["wheel"] = wheel_info
        checks.append({"name": "wheel_build", "ok": wheel_info["ok"], **wheel_info})

        integrity_ok = False
        integrity_details: dict[str, Any] = {}
        if wheel_path is not None:
            try:
                verification = packaging.verify_release(wheel_path, smoke=False)
                integrity_ok = bool(verification.get("ok"))
                integrity_details = {
                    "kind": verification.get("kind"),
                    "version": verification.get("version"),
                    "errors": verification.get("errors", []),
                    "completeness_ok": verification.get("completeness", {}).get("ok"),
                    "wheel_ok": verification.get("wheel", {}).get("ok"),
                }
            except Exception as exc:
                integrity_details = {"error": f"{type(exc).__name__}: {exc}"}
        else:
            integrity_details = {"error": "wheel unavailable"}
        checks.append({"name": "wheel_integrity", "ok": integrity_ok, **integrity_details})

        venv_dir = work_dir / "venv"
        project_dir = work_dir / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        venv_python: Path | None = None
        if wheel_path is not None:
            venv_python, install_info = _install_venv(wheel_path, venv_dir)
        else:
            install_info = {"ok": False, "error": "wheel unavailable"}
        install_ok = bool(
            install_info.get("ok")
            and venv_python is not None
            and venv_dir.is_dir()
            and SOURCE_ROOT not in venv_dir.parents
        )
        checks.append(
            {
                "name": "venv_install",
                "ok": install_ok,
                "venv": str(venv_dir),
                **install_info,
            }
        )

        python = str(venv_python) if venv_python is not None else None
        cli = str(_venv_executable(venv_dir, "openscissors")) if install_ok else None
        if install_ok and python is not None and cli is not None:
            provenance, provenance_error = _package_provenance(python)
            provenance_ok = False
            provenance_details: dict[str, Any] = {"error": provenance_error}
            if provenance is not None:
                origin = Path(provenance["origin"])
                origin_in_venv = venv_dir in origin.parents
                origin_in_source = SOURCE_ROOT in origin.parents
                provenance_ok = origin_in_venv and not origin_in_source
                provenance_details = {
                    **provenance,
                    "origin_in_venv": origin_in_venv,
                    "origin_in_source": origin_in_source,
                }
                if provenance_ok:
                    report["versions"]["openscissors"] = provenance[
                        "distribution_version"
                    ]
            checks.append(
                {
                    "name": "installed_package",
                    "ok": provenance_ok,
                    **provenance_details,
                }
            )

            assets, assets_error = _packaged_assets(python)
            if assets is None:
                checks.append(
                    {
                        "name": "packaged_assets",
                        "ok": False,
                        "error": assets_error,
                    }
                )
            else:
                expected = assets["expected"]
                assets_ok = (
                    not assets["missing"]
                    and not assets["missing_brands"]
                    and not assets["incomplete_packages"]
                    and not assets["json_errors"]
                    and len(assets["brands"]) >= expected["brands"]
                    and assets["skill_count"] >= expected["skills"]
                    and assets["package_count"] >= expected["packages"]
                )
                checks.append(
                    {
                        "name": "packaged_assets",
                        "ok": assets_ok,
                        "package_dir": assets["package_dir"],
                        "brands": assets["brands"],
                        "skill_count": assets["skill_count"],
                        "package_count": assets["package_count"],
                        "missing": assets["missing"],
                        "missing_brands": assets["missing_brands"],
                        "incomplete_packages": assets["incomplete_packages"],
                        "json_errors": assets["json_errors"],
                    }
                )

            console_script = Path(cli)
            cli_ok = console_script.is_file()
            checks.append(
                {
                    "name": "console_script",
                    "ok": cli_ok,
                    "path": cli,
                }
            )
            if cli_ok:
                _cli_checks(cli, project_dir, checks)
        else:
            for name in (
                "installed_package",
                "packaged_assets",
                "console_script",
                "cli_help",
                "cli_schema",
                "cli_skills",
                "cli_brands",
                "cli_components",
            ):
                checks.append(
                    {"name": name, "ok": False, "error": "wheel installation failed"}
                )

        ffmpeg_info = _ffmpeg_diagnostics()
        checks.append({"name": "ffmpeg_diagnostics", **ffmpeg_info})
        report["versions"]["ffmpeg"] = ffmpeg_info.get("ffmpeg_version")
        report["versions"]["ffprobe"] = ffmpeg_info.get("ffprobe_version")
        node_version = shutil.which("node") and _command_version(["node", "--version"])
        report["versions"]["node"] = node_version

        if install_ok and cli is not None:
            fonts = _font_diagnostics(python or "")
            checks.append({"name": "font_diagnostics", **fonts})
            _render_checks(
                cli,
                shutil.which("ffmpeg"),
                shutil.which("ffprobe"),
                project_dir,
                checks,
            )
            if (project_dir / "project.osc.json").is_file():
                _mcp_check(python or "", project_dir, checks)
            else:
                checks.append(
                    {
                        "name": "mcp_stdio",
                        "ok": False,
                        "error": "project was not created before MCP verification",
                    }
                )
        else:
            checks.append(
                {
                    "name": "font_diagnostics",
                    "ok": False,
                    "error": "wheel installation failed",
                }
            )
            checks.append(
                {
                    "name": "render_workflow",
                    "ok": False,
                    "error": "wheel installation failed",
                }
            )
            checks.append(
                {
                    "name": "render_probe",
                    "ok": False,
                    "error": "wheel installation failed",
                }
            )
            checks.append(
                {
                    "name": "mcp_stdio",
                    "ok": False,
                    "error": "wheel installation failed",
                }
            )
    finally:
        if temporary and not args.keep:
            shutil.rmtree(work_dir, ignore_errors=True)
            report["work_dir_removed"] = True

    failed = [item["name"] for item in checks if not item["ok"]]
    report["checks"] = checks
    report["summary"] = {
        "total": len(checks),
        "passed": len(checks) - len(failed),
        "failed": len(failed),
        "failed_checks": failed,
    }
    report["ok"] = not failed
    text = (
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        + "\n"
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf8")
    print(text, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
