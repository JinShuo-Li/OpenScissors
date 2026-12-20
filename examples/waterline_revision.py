"""Reproducible synthetic Waterline revision walkthrough.

Demonstrates the editorial tools on the generated Waterline twin (never on the
external reference film):

1. Mark an incorrect baked label using region classification and source mapping.
2. Propose and apply a feathered repair without touching the target picture
   layer, then inspect the saved revision and before/after loop.
3. Swap only the closing brush title artwork with preserved SVG master and PNG.
4. Compute real glyph coverage, choose a single fallback font, and replace only
   the closing title card lettering.
5. Render multi-aspect previews for the closing title card and vector artwork.
6. Report saved project revisions, sidecars and generated artifact hashes.

    python examples/waterline_revision.py demo/editorial
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from revision_fixture import (
    FPS,
    LABEL_BOX,
    REPAIR_WINDOW,
    build_project,
    generate_media,
)

from openscissors import FrameRange
from openscissors.moments import (
    classify_region,
    map_source_range,
    select,
)
from openscissors.repair import (
    RepairRequest,
    apply_repair,
    before_after_loop,
    inspect_repair,
    plan_repair,
)
from openscissors.store import Store
from openscissors.typography import (
    TitleStyle,
    TypographyRequest,
    apply_typography,
    find_typography,
    glyph_coverage,
    plan_typography,
    preview_typography,
    save_title_style,
)

EXAMPLE_ID = "waterline-editorial-example/1"
LATIN_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 .,:;-·"
CJK_CHARS = "水线合成修订基准剪辑与配乐"
ASPECTS = [
    ("16:9", 640, 360),
    ("9:16", 360, 640),
    ("1:1", 480, 480),
]
CLOSING_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 96">
  <defs>
    <linearGradient id="ember" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="#FF8E66"/>
      <stop offset="1" stop-color="#FAEBC8"/>
    </linearGradient>
  </defs>
  <path d="M14 70 C52 18 84 86 126 38 C160 4 186 72 228 30 C258 8 286 44 308 22"
        fill="none" stroke="url(#ember)" stroke-width="14"
        stroke-linecap="round"/>
  <path d="M28 30 C74 62 112 14 158 56 C194 82 238 38 286 68"
        fill="none" stroke="#FAEBC8" stroke-width="6"
        stroke-linecap="round" opacity="0.85"/>
  <ellipse cx="58" cy="48" rx="10" ry="7" fill="#FF8E66"/>
  <ellipse cx="270" cy="54" rx="9" ry="6" fill="#FAEBC8"/>
</svg>"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _artifact(path: Path, root: Path) -> dict[str, Any]:
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _make_font(path: Path, chars: str, family: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    order = [".notdef"]
    glyphs = {".notdef": TTGlyphPen(None).glyph()}
    cmap: dict[int, str] = {}
    for char in dict.fromkeys(chars):
        name = f"uni{ord(char):04X}"
        pen = TTGlyphPen(None)
        pen.moveTo((0, 0))
        pen.lineTo((0, 500))
        pen.lineTo((400, 500))
        pen.lineTo((400, 0))
        pen.closePath()
        glyphs[name] = pen.glyph()
        order.append(name)
        cmap[ord(char)] = name
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(cmap)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({glyph: (500, 0) for glyph in order})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": family, "styleName": "Regular"})
    builder.setupOS2()
    builder.setupPost()
    builder.save(str(path))
    return path


def _synthetic_fonts(root: Path) -> tuple[str, str]:
    latin = _make_font(
        root / "fonts" / "editorial-latin.ttf", LATIN_CHARS, "Editorial Latin"
    )
    full = _make_font(
        root / "fonts" / "editorial-full.ttf",
        LATIN_CHARS + CJK_CHARS,
        "Editorial Full",
    )
    return (
        latin.relative_to(root).as_posix(),
        full.relative_to(root).as_posix(),
    )


def run(directory: Path | str, *, force: bool = False) -> dict[str, Any]:
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    project_path = root / "waterline-revision.osc.json"
    artifacts_dir = root / "artifacts"
    sidecar_dir = root / ".osc" / "editorial"
    if project_path.exists():
        if not force:
            raise FileExistsError(
                f"{project_path} already exists; pass --force to regenerate"
            )
        project_path.unlink()
    if force:
        shutil.rmtree(sidecar_dir, ignore_errors=True)
        shutil.rmtree(artifacts_dir, ignore_errors=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    generate_media(root, force=force)
    project = build_project(root)
    latin_font, full_font = _synthetic_fonts(root)
    store = Store(project_path)
    store.create(project)
    revisions: list[dict[str, Any]] = [
        {
            "name": "original",
            "revision": 0,
            "path": project_path.name,
            "sha256": _sha256(project_path),
        }
    ]

    # 1. Mark the incorrect baked label with optional inspection evidence.
    label_region = (
        LABEL_BOX["x"],
        LABEL_BOX["y"],
        LABEL_BOX["width"],
        LABEL_BOX["height"],
    )
    probe_frame = REPAIR_WINDOW[0] + 32
    verdict = classify_region(project, root, probe_frame, label_region)
    selection = select(project, root, frame=probe_frame, region=label_region)
    occurrences = map_source_range(
        project,
        start=Fraction(REPAIR_WINDOW[0], FPS),
        end=Fraction(REPAIR_WINDOW[1], FPS),
        asset="aerial",
    )
    baked_label = {
        "frame": probe_frame,
        "span": {"start": REPAIR_WINDOW[0], "end": REPAIR_WINDOW[1]},
        "region": LABEL_BOX,
        "verdict": verdict["verdict"],
        "editable_text": verdict["editable_text"],
        "baked_text": verdict["baked_text"],
        "classification": verdict["objects"][0],
        "selection": {
            "count": selection["count"],
            "ids": [match["id"] for match in selection["matches"]],
        },
        "source_occurrences": [
            {
                "id": row["id"],
                "clip": row["clip"],
                "track": row["track"],
                "source": row["source"],
                "timeline": row["timeline"],
                "affected": row["affected"],
            }
            for row in occurrences["occurrences"]
            if row["clip"] == "last-light"
        ],
        "claim": "Incorrect baked label on the aerial picture; replace with clean source.",
    }

    # 2. Propose and apply the feathered repair on the clean source window.
    repair_request = RepairRequest(
        track="Picture",
        clip_id="last-light",
        region=label_region,
        span=FrameRange(start=REPAIR_WINDOW[0], end=REPAIR_WINDOW[1]),
        source_offset=Fraction(REPAIR_WINDOW[1] - REPAIR_WINDOW[0], FPS),
        feather=0.03,
        padding=0.02,
        mask_shape="rectangle",
        label="Remove incorrect baked label",
    )
    before_repair = store.load()
    repair_proposal = plan_repair(before_repair, root, repair_request)
    assert repair_proposal["dry_run"] is True and repair_proposal["applied"] is False
    repair_result = apply_repair(store, repair_request, expected=0)
    assert repair_result["applied"] is True and repair_result["revision"] == 1
    after_repair = store.load()
    revisions.append(
        {
            "name": "repair",
            "revision": after_repair.revision,
            "instance": repair_result["instance"],
            "path": project_path.name,
            "sha256": _sha256(project_path),
            "sidecar": ".osc/editorial/repair.json",
        }
    )
    loop_path = artifacts_dir / "repair-before-after.png"
    loop = before_after_loop(
        before_repair,
        after_repair,
        root,
        loop_path,
        span=FrameRange(start=REPAIR_WINDOW[0], end=REPAIR_WINDOW[1]),
        instance=repair_result["instance"],
        max_frames=8,
        tile_width=180,
        overwrite=True,
    )
    loop_metadata = {
        "kind": loop["kind"],
        "span": loop["span"],
        "identical_frames": loop["identical_frames"],
        "changed_frames": loop["changed_frames"],
        "loop": loop["loop"],
        "revision": loop["revision"],
        "output": _artifact(loop_path, root),
        "animation": _artifact(loop_path.with_suffix(".gif"), root),
        "frames": [
            {
                "frame": row["frame"],
                "opacity": row.get("opacity"),
                "mean_abs_diff": row["mean_abs_diff"],
                "changed_pixel_fraction": row["changed_pixel_fraction"],
                "identical": row["identical"],
            }
            for row in loop["frames"]
        ],
    }
    repair_report = {
        "request": repair_request.model_dump(mode="json"),
        "plan": {
            "dry_run": repair_proposal["dry_run"],
            "operations": repair_proposal["operations"],
            "patch": {
                "clip": repair_proposal["patch"]["clip"],
                "track": repair_proposal["patch"]["track"],
                "asset": repair_proposal["patch"]["asset"],
                "span": repair_proposal["patch"]["span"],
                "source_box": repair_proposal["patch"]["source_box"],
                "mask": repair_proposal["patch"]["mask"],
                "handles": repair_proposal["patch"]["handles"],
            },
            "hints": repair_proposal["hints"],
        },
        "applied": {
            "instance": repair_result["instance"],
            "revision": repair_result["revision"],
            "undo_available": repair_result["undo_available"],
        },
        "inspection": inspect_repair(
            after_repair, root, instance=repair_result["instance"]
        ),
        "before_after": loop_metadata,
    }

    # 3. Swap only the closing brush artwork; the opening brush stays untouched.
    discovery = find_typography(after_repair, root)
    art_plan = plan_typography(
        after_repair,
        root,
        TypographyRequest(
            action="replace_art",
            target={"clip": "brush-closing"},
            svg_markup=CLOSING_SVG,
            label="Revised closing brush lettering",
        ),
    )
    art_result = apply_typography(
        store,
        TypographyRequest(
            action="replace_art",
            target={"clip": "brush-closing"},
            svg_markup=CLOSING_SVG,
            label="Revised closing brush lettering",
        ),
        expected=1,
    )
    assert art_result["applied"] is True and art_result["revision"] == 2
    after_art = store.load()
    revisions.append(
        {
            "name": "closing-brush-art",
            "revision": after_art.revision,
            "path": project_path.name,
            "sha256": _sha256(project_path),
            "sidecar": ".osc/editorial/typography.json",
        }
    )
    brush_clips = {
        clip.id: clip
        for track in after_art.sequence("main").tracks
        if track.id == "Brush"
        for clip in track.clips
    }
    art_report = {
        "discovery_count": discovery["count"],
        "discovery_kinds": sorted({row["kind"] for row in discovery["objects"]}),
        "planned_operations": [op["op"] for op in art_plan["operations"]],
        "revision": art_result["revision"],
        "changed_assets": [
            change["path"]
            for change in art_result["proposed_changes"]
            if change["path"].startswith("assets/")
        ],
        "preserved_master": art_result["svg"]["master"],
        "png_path": art_result["svg"]["png_path"],
        "raster": art_result["raster"],
        "opening_clip_asset": brush_clips["brush-opening"].asset,
        "closing_clip_asset": brush_clips["brush-closing"].asset,
        "warnings": art_result["warnings"],
        "hints": art_result["hints"],
        "inspection": find_typography(
            after_art, root, kind="art", clip="brush-closing"
        ),
    }

    # 4. Real glyph coverage and single-font fallback for the closing title.
    closing_text = "OpenScissors · 水线"
    coverage = glyph_coverage(closing_text, latin_font, root=root)
    with_fallback = glyph_coverage(
        closing_text, latin_font, root=root, fallbacks=(full_font,)
    )
    text_request = TypographyRequest(
        action="replace_text",
        target={"clip": "title-closing", "line": 0},
        text=closing_text,
        font_file=latin_font,
        fallback_fonts=(full_font,),
        require_coverage=True,
        label="Closing title fallback lettering",
    )
    text_plan = plan_typography(after_art, root, text_request)
    assert text_plan["glyph_coverage"][0]["fallback_used"] is True
    text_result = apply_typography(store, text_request, expected=2)
    assert text_result["applied"] is True and text_result["revision"] == 3
    after_text = store.load()
    revisions.append(
        {
            "name": "closing-title-lettering",
            "revision": after_text.revision,
            "path": project_path.name,
            "sha256": _sha256(project_path),
            "sidecar": ".osc/editorial/typography.json",
        }
    )
    style = TitleStyle(
        name="closing_signature",
        font="Editorial Full",
        font_file=full_font,
        size=0.064,
        color="#FFFDF1",
        weight="regular",
        align="center",
        leading=1.1,
    )
    save_title_style(root, style, overwrite=True)
    card_assets = {
        clip.id: clip.asset
        for track in after_text.sequence("main").tracks
        if track.id == "Titles"
        for clip in track.clips
    }
    closing_line = after_text.asset(card_assets["title-closing"]).card.lines[0]
    opening_line = after_text.asset(card_assets["title-opening"]).card.lines[0]
    typography_report = {
        "text": closing_text,
        "coverage_without_fallback": {
            "ok": coverage["ok"],
            "coverage": coverage["coverage"],
            "missing": coverage["missing"],
        },
        "coverage_with_fallback": {
            "ok": with_fallback["ok"],
            "coverage": with_fallback["coverage"],
            "remaining_missing": with_fallback["remaining_missing"],
            "fallback_chain_used": with_fallback["fallback_chain_used"],
            "alone_ok": with_fallback["fallbacks"][0]["alone_ok"],
        },
        "plan": {
            "glyph_coverage": text_plan["glyph_coverage"],
            "hints": text_plan["hints"],
            "warnings": text_plan["warnings"],
        },
        "applied": {
            "revision": text_result["revision"],
            "line": closing_line.model_dump(mode="json"),
            "opening_line": opening_line.model_dump(mode="json"),
            "closing_asset": card_assets["title-closing"],
            "opening_asset": card_assets["title-opening"],
        },
        "reusable_style": style.model_dump(mode="json"),
        "style_sidecar": ".osc/editorial/styles.json",
        "inspection": find_typography(
            after_text, root, kind="card", clip="title-closing"
        ),
    }

    # 5. Multi-aspect previews for the edited closing card and vector artwork.
    card_preview_dir = artifacts_dir / "previews-card"
    card_preview = preview_typography(
        after_text,
        root,
        {"clip": "title-closing"},
        aspects=ASPECTS,
        output_dir=card_preview_dir,
        background="#10181C",
        overwrite=True,
    )
    art_preview_dir = artifacts_dir / "previews-art"
    art_preview = preview_typography(
        after_text,
        root,
        {"clip": "brush-closing"},
        aspects=ASPECTS,
        output_dir=art_preview_dir,
        background="#10181C",
        overwrite=True,
    )
    preview_report = {
        "card": {
            "target": card_preview["target"],
            "aspects": [
                {
                    "aspect": row["aspect"],
                    "width": row["width"],
                    "height": row["height"],
                    "overflow": row["overflow"],
                    "overflow_lines": row["overflow_lines"],
                    "glyph_coverage": row["glyph_coverage"],
                    "cache": row["cache"],
                    "artifact": _artifact(Path(row["output"]), root),
                }
                for row in card_preview["aspects"]
            ],
        },
        "art": {
            "target": art_preview["target"],
            "aspects": [
                {
                    "aspect": row["aspect"],
                    "width": row["width"],
                    "height": row["height"],
                    "cache": row["cache"],
                    "artifact": _artifact(Path(row["output"]), root),
                }
                for row in art_preview["aspects"]
            ],
            "requirements": art_preview["aspects"][0]["requirements"],
        },
    }

    final_project = store.load()
    return {
        "example": EXAMPLE_ID,
        "label": "synthetic",
        "root": str(root),
        "project": {
            "path": project_path.name,
            "revision": final_project.revision,
            "sha256": _sha256(project_path),
        },
        "baked_label": baked_label,
        "repair": repair_report,
        "closing_art": art_report,
        "typography": typography_report,
        "previews": preview_report,
        "revisions": revisions,
        "sidecars": {
            "repair": ".osc/editorial/repair.json"
            if (sidecar_dir / "repair.json").is_file()
            else None,
            "typography": ".osc/editorial/typography.json"
            if (sidecar_dir / "typography.json").is_file()
            else None,
            "styles": ".osc/editorial/styles.json"
            if (sidecar_dir / "styles.json").is_file()
            else None,
        },
        "next_actions": [
            "Run with --force to rebuild the synthetic example from scratch.",
            "Inspect artifacts/repair-before-after.gif for the repair fade interval.",
            "Inspect artifacts/previews-card and artifacts/previews-art for aspect checks.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Output directory")
    parser.add_argument(
        "--force", action="store_true", help="Regenerate existing project and artifacts"
    )
    args = parser.parse_args(argv)
    report = run(args.directory, force=args.force)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
