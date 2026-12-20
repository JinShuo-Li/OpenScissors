"""License normalization, aggregation, and NOTICE.txt generation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ._constants import NOTICE_FORMAT
from ._strict import _slug


def _normalize_license(value: Any, *, root: Path | None = None, label: str = "license") -> dict | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label} must not be empty")
        return {"id": None, "name": text, "text": None, "redistributable": None}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a string or object")
    text = value.get("text")
    if value.get("file") is not None:
        raw = Path(str(value["file"]))
        if not raw.is_absolute() and root is not None:
            raw = root / raw
        try:
            text = raw.read_text(encoding="utf8")
        except OSError as exc:
            raise ValueError(f"Unable to read {label} file: {raw.name}") from exc
    notice_extra = value.get("notice")
    if notice_extra not in (None, ""):
        if not isinstance(notice_extra, str):
            raise ValueError(f"{label} notice must be a string")
        text = f"{text.rstrip()}\n\n{notice_extra.strip()}" if text else notice_extra
    name = value.get("name") or value.get("title") or value.get("id")
    license_id = value.get("id")
    redistributable = value.get("redistributable")
    if redistributable is not None and not isinstance(redistributable, bool):
        raise ValueError(f"{label} redistributable must be boolean or null")
    if license_id is not None and not isinstance(license_id, str):
        raise ValueError(f"{label} id must be a string")
    if text is not None and not isinstance(text, str):
        raise ValueError(f"{label} text must be a string")
    if name is not None and not isinstance(name, str):
        raise ValueError(f"{label} name must be a string")
    if not name and not text:
        raise ValueError(f"{label} requires id, name or text")
    return {
        "id": license_id,
        "name": name,
        "text": text,
        "redistributable": redistributable,
    }




def _license_key(spec: dict) -> str:
    return json.dumps(
        [spec.get("id"), spec.get("name"), spec.get("text"), spec.get("redistributable")],
        ensure_ascii=False,
        sort_keys=True,
    )




def _finalize_licenses(
    raw_deps: list[dict],
    standalone: list[tuple[dict, list[str]]],
) -> dict:
    buckets: dict[str, dict] = {}
    for dep in raw_deps:
        spec = dep.get("license")
        if not spec:
            continue
        bucket = buckets.setdefault(_license_key(spec), {"spec": spec, "dependencies": set()})
        bucket["dependencies"].add(dep["id"])
    for spec, attached in standalone:
        bucket = buckets.setdefault(_license_key(spec), {"spec": spec, "dependencies": set()})
        bucket["dependencies"].update(attached)
    ordered = sorted(
        buckets.items(),
        key=lambda item: (
            item[1]["spec"].get("id") or _slug(item[1]["spec"].get("name") or "license", "license"),
            item[0],
        ),
    )
    used: set[str] = set()
    notices = []
    by_key: dict[str, dict] = {}
    for key, bucket in ordered:
        spec = bucket["spec"]
        base = spec.get("id") or _slug(spec.get("name") or "license", "license")
        notice_id = base
        if notice_id in used:
            notice_id = f"{base}-{hashlib.sha256(key.encode('utf8')).hexdigest()[:8]}"
            counter = 2
            while notice_id in used:
                notice_id = (
                    f"{base}-{hashlib.sha256(key.encode('utf8')).hexdigest()[:8]}-{counter}"
                )
                counter += 1
        used.add(notice_id)
        notice = {
            "id": notice_id,
            "name": spec.get("name"),
            "text": spec.get("text"),
            "redistributable": spec.get("redistributable"),
            "dependencies": sorted(bucket["dependencies"]),
        }
        notices.append(notice)
        by_key[key] = notice
    for dep in raw_deps:
        spec = dep.get("license")
        if not spec:
            dep["license"] = None
            continue
        notice = by_key[_license_key(spec)]
        dep["license"] = {
            "id": notice["id"],
            "name": notice["name"],
            "redistributable": notice["redistributable"],
        }
    notices.sort(key=lambda item: item["id"])
    return {"format": NOTICE_FORMAT, "count": len(notices), "notices": notices}




def notice_text(name: str | None, revision: int, licenses: dict) -> str:
    """Render the deterministic NOTICE.txt text preserving verbatim license notices."""
    label = name or "OpenScissors project"
    lines = [
        "OpenScissors handoff notice",
        f"Project: {label} (revision {revision})",
        "",
        "This file preserves the license notices for dependencies distributed with",
        "this handoff. License texts are reproduced verbatim below.",
    ]
    notices = licenses.get("notices", [])
    if not notices:
        lines.extend(
            [
                "",
                "No third-party license notices were supplied for this handoff.",
                "Bundled dependencies remain subject to their original licenses.",
            ]
        )
    for notice in notices:
        lines.extend(["", "=" * 78])
        title = notice["id"]
        if notice.get("name") and notice.get("name") != notice["id"]:
            title = f"{title} — {notice['name']}"
        lines.append(title)
        redistributable = notice.get("redistributable")
        permission = (
            "unspecified"
            if redistributable is None
            else ("yes" if redistributable else "no")
        )
        lines.append(f"Redistributable: {permission}")
        attached = notice.get("dependencies") or []
        lines.append(f"Used by: {', '.join(attached) if attached else 'package'}")
        lines.append("-" * 78)
        text = notice.get("text")
        if text:
            lines.extend(text.splitlines())
        else:
            lines.append("(No license text supplied.)")
    lines.extend(["", "=" * 78])
    return "\n".join(lines) + "\n"
