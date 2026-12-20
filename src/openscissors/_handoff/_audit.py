"""Loss-report validation and interchange structure audits."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import xml.etree.ElementTree as ET
from typing import Any

from ..model import Project
from ._constants import AUDIT_FORMAT
from ._strict import loads_strict


def _validate_loss_report(report: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, dict):
        return ["loss report is not an object"]
    if report.get("format") != "openscissors.loss-report/1":
        errors.append("unexpected loss report format")
    losses = report.get("losses")
    if not isinstance(losses, list):
        errors.append("losses must be a list")
        return errors
    if report.get("count") != len(losses):
        errors.append("loss count does not equal losses length")
    by_category: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    seen: set[str] = set()
    for index, item in enumerate(losses):
        if not isinstance(item, dict):
            errors.append(f"loss #{index} is not an object")
            continue
        for key in ("code", "category", "severity", "target", "message"):
            if not isinstance(item.get(key), str) or not item.get(key):
                errors.append(f"loss #{index} missing {key}")
        if item.get("severity") not in ("lossy", "approximated", "unsupported"):
            errors.append(f"loss #{index} has invalid severity")
        if not isinstance(item.get("details"), dict):
            errors.append(f"loss #{index} details must be an object")
        if "preserved_by_extension" not in item:
            errors.append(f"loss #{index} missing preserved_by_extension flag")
        key = json.dumps(
            [item.get("code"), item.get("category"), item.get("target"), item.get("details")],
            sort_keys=True,
            ensure_ascii=False,
        )
        if key in seen:
            errors.append(f"duplicate loss entry at #{index}")
        seen.add(key)
        by_category[item.get("category", "")] = by_category.get(item.get("category", ""), 0) + 1
        by_severity[item.get("severity", "")] = by_severity.get(item.get("severity", ""), 0) + 1
    counts = report.get("counts") or {}
    if counts.get("by_category") != dict(sorted(by_category.items())):
        errors.append("category counts do not match losses")
    if counts.get("by_severity") != dict(sorted(by_severity.items())):
        errors.append("severity counts do not match losses")
    if report.get("has_unsupported") != any(
        item.get("severity") == "unsupported" for item in losses if isinstance(item, dict)
    ):
        errors.append("has_unsupported flag is inconsistent")
    return errors




def _validate_edl_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    lines = content.splitlines()
    if not any(line.startswith("TITLE:") for line in lines):
        errors.append("missing TITLE header")
    else:
        checks.append("title header")
    if not any(line.startswith("FCM:") for line in lines):
        errors.append("missing FCM header")
    else:
        checks.append("fcm header")
    event_re = re.compile(
        r"^(\d{3,})\s+(\S+)\s+(\S+)\s+(.*?)\s*"
        r"(\d+:\d{2}:\d{2}[:;]\d{2,})\s+(\d+:\d{2}:\d{2}[:;]\d{2,})\s+"
        r"(\d+:\d{2}:\d{2}[:;]\d{2,})\s+(\d+:\d{2}:\d{2}[:;]\d{2,})\s*$"
    )
    events = 0
    for line in lines:
        match = event_re.match(line)
        if match:
            events += 1
    if events == 0:
        errors.append("no EDL events found")
    else:
        checks.append(f"{events} event lines")
    return {"format": "edl", "valid": not errors, "errors": errors, "checks": checks, "events": events}




def _validate_fcpxml_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        return {"format": "fcpxml", "valid": False, "errors": [f"XML parse error: {exc}"], "checks": []}
    if root.tag != "fcpxml":
        errors.append(f"unexpected root element {root.tag}")
    else:
        checks.append("fcpxml root")
    if root.get("version") is None:
        errors.append("missing version attribute")
    else:
        checks.append(f"version {root.get('version')}")
    resources = root.find("resources")
    resource_ids = set()
    if resources is None:
        errors.append("missing resources element")
    else:
        for element in resources:
            if element.get("id"):
                resource_ids.add(element.get("id"))
        checks.append(f"{len(resource_ids)} resources")
    spines = root.findall(".//spine")
    if not spines:
        errors.append("missing spine")
    else:
        clip_elements = [child for spine in spines for child in list(spine)]
        if not clip_elements:
            errors.append("spine has no clips")
        else:
            checks.append(f"{len(clip_elements)} spine children")
            for child in clip_elements:
                ref = child.get("ref")
                if ref and resources is not None and ref not in resource_ids:
                    errors.append(f"unresolved resource ref {ref}")
    return {"format": "fcpxml", "valid": not errors, "errors": errors, "checks": checks}




def _validate_otio_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    try:
        document = loads_strict(content)
    except ValueError as exc:
        return {"format": "otio", "valid": False, "errors": [str(exc)], "checks": []}
    if not isinstance(document, dict):
        return {"format": "otio", "valid": False, "errors": ["document is not an object"], "checks": []}
    schema = document.get("OTIO_SCHEMA")
    if not isinstance(schema, str) or not schema.startswith("Timeline.1"):
        errors.append("missing Timeline.1 schema")
    else:
        checks.append(schema)
    tracks = document.get("tracks")
    if not isinstance(tracks, dict) or not isinstance(tracks.get("children"), list):
        errors.append("timeline tracks are missing")
        return {"format": "otio", "valid": not errors, "errors": errors, "checks": checks}
    track_count = 0
    clip_count = 0
    for track in tracks["children"]:
        if not isinstance(track, dict) or not str(track.get("OTIO_SCHEMA", "")).startswith("Track.1"):
            errors.append("track child is not a Track.1 object")
            continue
        track_count += 1
        for child in track.get("children") or []:
            schema_value = str(child.get("OTIO_SCHEMA", "")) if isinstance(child, dict) else ""
            if schema_value.startswith("Clip.1"):
                clip_count += 1
                source_range = child.get("source_range")
                if isinstance(source_range, dict):
                    start = source_range.get("start_time", {})
                    duration = source_range.get("duration", {})
                    for label, value in (("start_time", start), ("duration", duration)):
                        rate = value.get("rate") if isinstance(value, dict) else None
                        if not isinstance(rate, (int, float)) or rate <= 0:
                            errors.append(f"clip {label} has invalid rate")
    if track_count == 0:
        errors.append("no tracks found")
    else:
        checks.append(f"{track_count} tracks")
    if clip_count == 0:
        errors.append("no clips found")
    else:
        checks.append(f"{clip_count} clips")
    return {"format": "otio", "valid": not errors, "errors": errors, "checks": checks}




def exchange_loss_audit(
    project: Project,
    *,
    sequence: str = "main",
    formats: tuple[str, ...] = ("edl", "fcpxml", "otio"),
    include_extensions: bool = False,
) -> dict:
    """Export NLE formats and audit the loss report with independent validators.

    OpenTimelineIO and NLE binaries are not required: structural checks parse
    the generated EDL/FCPXML/OTIO independently. External editor availability is
    reported so a caller can label the remaining external limitation.
    """
    from ..interchange import export_interchange

    seq = project.sequence(sequence)
    report: dict[str, Any] = {"formats": {}}
    all_valid = True
    for fmt in formats:
        result = export_interchange(
            project,
            fmt,
            sequence,
            include_extensions=include_extensions,
            name=None,
        )
        content = result["content"]
        if fmt == "edl":
            structure = _validate_edl_structure(content, seq, project)
        elif fmt == "fcpxml":
            structure = _validate_fcpxml_structure(content, seq, project)
        elif fmt == "otio":
            structure = _validate_otio_structure(content, seq, project)
        else:
            raise ValueError(f"Unsupported exchange format: {fmt}")
        loss_errors = _validate_loss_report(result["loss_report"])
        loss_codes = sorted({item["code"] for item in result["losses"]})
        extension_present = {
            "edl": "* OSC EXTENSION:" in content,
            "fcpxml": "openscissors-extension:" in content,
            "otio": "openscissors_extension" in content,
        }[fmt]
        if include_extensions != extension_present:
            loss_errors.append("extension presence does not match include_extensions flag")
        if not include_extensions and any(
            item.get("preserved_by_extension") for item in result["losses"]
        ):
            loss_errors.append("loss report claims extension preservation without extensions")
        expected_losses: list[str] = []
        for sequence_obj in project.sequences:
            if sequence_obj.cues:
                expected_losses.append("captions.unsupported")
                break
        for dep_sequence in project.sequences:
            if any(clip.nested for track in dep_sequence.tracks for clip in track.clips):
                expected_losses.append("nested.sequence")
                break
        if any(asset.kind in ("solid", "card") for asset in project.assets):
            expected_losses.append("embedded.asset")
        missing_expected = sorted(set(expected_losses) - set(loss_codes))
        if missing_expected:
            loss_errors.append(
                "expected loss codes absent: " + ", ".join(missing_expected)
            )
        valid = structure["valid"] and not loss_errors
        all_valid = all_valid and valid
        report["formats"][fmt] = {
            "format": fmt,
            "valid": valid,
            "structure": structure,
            "loss_report_valid": not loss_errors,
            "loss_report_errors": loss_errors,
            "loss_count": result["loss_count"],
            "loss_codes": loss_codes,
            "loss_counts": result["loss_counts"],
            "has_unsupported": result["loss_report"]["has_unsupported"],
            "extensions": include_extensions,
        }
    nle_binaries = [
        name
        for name in ("kdenlive", "shotcut", "resolve", "davinci-resolve", "melt", "blender")
        if shutil.which(name)
    ]
    otio_installed = importlib.util.find_spec("opentimelineio") is not None
    limitations: list[str] = []
    if not nle_binaries:
        limitations.append("No NLE binary is installed; exchange was validated structurally, not by importing into an editor.")
    if not otio_installed:
        limitations.append("The OpenTimelineIO Python package is not installed; OTIO was validated by independent JSON schema checks.")
    return {
        "format": AUDIT_FORMAT,
        "ok": all_valid,
        "sequence": sequence,
        "revision": project.revision,
        "include_extensions": include_extensions,
        "formats": report["formats"],
        "external": {
            "nle_binaries": nle_binaries,
            "opentimelineio_installed": otio_installed,
            "limitations": limitations,
            "validator": "independent structural checks built into openscissors.handoff",
        },
    }
