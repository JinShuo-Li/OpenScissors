"""Bundled editorial Skills loaded as plain Markdown, never executable code."""

import re
from pathlib import Path
from typing import Any

SKILLS_DIR = Path(__file__).with_name("skills")
_NAME = r"^[a-z0-9][a-z0-9-]*$"


def _parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise ValueError("Skill front matter is missing a closing delimiter")
    meta: dict[str, Any] = {}
    for raw in lines[1:end]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"Invalid skill front matter line: {line}")
        key, value = (part.strip() for part in line.split(":", 1))
        value = value.strip("\"'")
        if value.startswith("[") and value.endswith("]"):
            items = [item.strip().strip("\"'") for item in value[1:-1].split(",")]
            meta[key] = [item for item in items if item]
        else:
            meta[key] = value
    body = "\n".join(lines[end + 1 :]).lstrip("\n")
    return meta, body


def _skill_path(name: str) -> Path:
    if not isinstance(name, str) or not Path(name).name == name or not name:
        raise ValueError("Skill name must be a plain file name")
    if not re.match(_NAME, name):
        raise ValueError(f"Invalid skill name: {name}")
    root = SKILLS_DIR.resolve()
    path = (root / f"{name}.md").resolve()
    if not path.is_relative_to(root):
        raise ValueError("Skill must stay inside the bundled skill directory")
    return path


def _read(path: Path, expected_kind: str | None = None) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"Unknown skill: {path.stem}")
    meta, body = _parse_front_matter(path.read_text(encoding="utf8"))
    name = str(meta.get("name") or path.stem)
    if name != path.stem:
        raise ValueError(f"Skill front matter name does not match file: {path.name}")
    kind = str(meta.get("kind") or "craft")
    if expected_kind is not None and kind != expected_kind:
        raise ValueError(f"Skill {name} is a {kind}, not a {expected_kind}")
    if not body.strip():
        raise ValueError(f"Skill {name} has no body")
    return {
        "name": name,
        "title": str(meta.get("title") or name.replace("-", " ").title()),
        "kind": kind,
        "summary": str(meta.get("summary") or ""),
        "tags": list(meta.get("tags") or []),
        "body": body,
        "path": path.name,
    }


def list_skills(kind: str | None = None) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(SKILLS_DIR.glob("*.md")):
        row = _read(path)
        if kind and row["kind"] != kind:
            continue
        rows.append({key: row[key] for key in ("name", "title", "kind", "summary", "tags")})
    order = {"base": 0, "workflow": 1, "craft": 2, "task": 3}
    return sorted(rows, key=lambda row: (order.get(row["kind"], 9), row["name"]))


def get_skill(name: str) -> dict[str, Any]:
    return _read(_skill_path(name))


def skill_body(name: str, kind: str | None = None) -> str:
    path = _skill_path(name)
    return _read(path, expected_kind=kind)["body"]
