import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from PIL import Image
from pydantic import ValidationError

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.captions import Cue, Style
from openscissors.edit import UpdateAsset, Visual
from openscissors.effects import Card, CardText, Picture
from openscissors.model import MediaInfo
from openscissors.store import ConflictError, Store
from openscissors.typography import (
    TitleStyle,
    TypographyRequest,
    apply_typography,
    choose_font_for_text,
    find_typography,
    get_title_style,
    glyph_coverage,
    load_title_styles,
    materialize_svg,
    plan_typography,
    preview_typography,
    rasterize_svg,
    rasterizer_status,
    save_title_style,
    svg_requirements,
)


def _make_font(path, chars, family="Editorial Sans"):
    path.parent.mkdir(parents=True, exist_ok=True)
    order = [".notdef"]
    glyphs = {".notdef": TTGlyphPen(None).glyph()}
    cmap = {}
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


def _fonts(root):
    basic = _make_font(root / "fonts" / "basic.ttf", "ABC abc")
    full = _make_font(root / "fonts" / "full.ttf", "ABC abc XYZ xyz")
    return basic, full


def _card(asset_id, text, *, font_file="fonts/basic.ttf", box=(0.1, 0.55, 0.8, 0.3)):
    return Asset(
        id=asset_id,
        kind="card",
        card=Card(
            box=box,
            fill="#000000AA",
            padding=0.02,
            lines=(
                CardText(
                    text=text,
                    font_file=font_file,
                    size=0.06,
                    color="#FFFFFF",
                    align="center",
                ),
            ),
        ),
    )


def _typography_project(root, *, extra_card=False, caption_emphasis=False, shared=True):
    _fonts(root)
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (80, 40), (200, 150, 50, 255)).save(media / "art.png")
    art = Asset(
        id="title-art",
        kind="image",
        path="media/art.png",
        info=MediaInfo(width=80, height=40, alpha=True, fingerprint="art-sha"),
    )
    cards = [
        _card("shared-card", "OpenScissors"),
        _card("title-opening-card", "Opening Stable"),
        _card("title-closing-card", "Closing Signature", box=(0.14, 0.6, 0.72, 0.3)),
    ]
    if shared:
        cards.append(_card("shared-text-card", "Shared Text"))
    cues = [
        Cue(
            id="cue-open",
            span=dict(start=0, end=20),
            text="ABC abc",
            style="Base",
        ),
        Cue(
            id="cue-close",
            span=dict(start=20, end=40),
            text="Closing ABC",
            style="Base",
        ),
    ]
    if caption_emphasis:
        cues.append(
            Cue(
                id="cue-emph",
                span=dict(start=40, end=50),
                text="Emphasis ABC",
                style="Base",
                emphasis=(dict(start=0, end=8, style="Base"),),
            )
        )
    tracks = [
        Track(
            id="Titles",
            kind="video",
            clips=(
                Clip(
                    id="title-opening",
                    asset="title-opening-card",
                    span=FrameRange(start=0, end=30),
                    picture=Picture(x=0.32, y=0.44, scale=0.6),
                ),
                Clip(
                    id="title-closing",
                    asset="title-closing-card",
                    span=FrameRange(start=40, end=70),
                    picture=Picture(x=0.68, y=0.54, scale=0.6),
                ),
            ),
        ),
        Track(
            id="Brush",
            kind="video",
            clips=(
                Clip(
                    id="brush-opening",
                    asset="title-art",
                    span=FrameRange(start=0, end=30),
                    picture=Picture(x=0.32, y=0.44, scale=0.5),
                ),
                Clip(
                    id="brush-closing",
                    asset="title-art",
                    span=FrameRange(start=40, end=70),
                    picture=Picture(x=0.68, y=0.54, scale=0.5),
                ),
            ),
        ),
    ]
    if extra_card:
        tracks.append(
            Track(
                id="Signatures",
                kind="video",
                clips=(
                    Clip(
                        id="shared-signature-open",
                        asset="shared-card",
                        span=FrameRange(start=30, end=40),
                    ),
                    Clip(
                        id="shared-signature-close",
                        asset="shared-text-card",
                        span=FrameRange(start=40, end=60),
                    ),
                    Clip(
                        id="opening-dup",
                        asset="title-opening-card",
                        span=FrameRange(start=70, end=80),
                    ),
                    Clip(
                        id="shared-text-dup",
                        asset="shared-text-card",
                        span=FrameRange(start=80, end=90),
                    ),
                ),
            )
        )
    style = Style(
        name="Base",
        font="Editorial Sans",
        size=18,
        color="#FFFFFF",
        font_file="fonts/basic.ttf",
        alignment=2,
        margin=8,
    )
    sequence = Sequence(
        id="main",
        width=320,
        height=180,
        fps=30,
        styles=(style,),
        cues=tuple(cues),
        tracks=tuple(tracks),
    )
    return Project(assets=(art, *cards), sequences=(sequence,))


def _line(project, asset_id, index=0):
    return project.asset(asset_id).card.lines[index]


def test_glyph_coverage_fallback_and_reusable_styles(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    project = _typography_project(root)
    basic = root / "fonts" / "basic.ttf"
    full = root / "fonts" / "full.ttf"
    assert basic.is_file() and full.is_file()
    external_full = _make_font(tmp_path / "external-full.ttf", "ABC abc XYZ xyz")

    coverage = glyph_coverage("ABC abc", "fonts/basic.ttf", root=root)
    assert coverage["kind"] == "glyph_coverage" and coverage["verified"] is True
    assert coverage["ok"] is True and coverage["coverage"] == 1.0
    assert coverage["missing"] == [] and coverage["font"]["family"] == "Editorial Sans"
    assert len(coverage["required"]) == 6
    missing = glyph_coverage("ABC xyz", "fonts/basic.ttf", root=root)
    assert missing["verified"] is True and missing["ok"] is False
    assert missing["coverage"] == 0.5
    assert [item["char"] for item in missing["missing"]] == ["x", "y", "z"]
    assert missing["remaining_missing"] == missing["missing"]
    union = glyph_coverage(
        "ABC xyz", "fonts/basic.ttf", root=root, fallbacks=("fonts/full.ttf",)
    )
    assert union["ok"] is True and union["remaining_missing"] == []
    assert union["fallback_chain_used"] == ["fonts/full.ttf"]
    assert union["fallbacks"][0]["alone_ok"] is True
    assert [item["char"] for item in union["fallbacks"][0]["covers"]] == ["x", "y", "z"]
    with pytest.raises(ValueError):
        glyph_coverage("A", "fonts/missing.ttf", root=root)

    chosen = choose_font_for_text(
        root,
        "ABC xyz",
        "fonts/basic.ttf",
        fallback_fonts=("fonts/full.ttf",),
        materialize=False,
    )
    assert chosen["font_file"] == "fonts/full.ttf"
    assert chosen["fallback_used"] is True and chosen["ok"] is True
    assert chosen["coverage"]["font"]["family"] == "Editorial Sans"
    external_choice = choose_font_for_text(
        root,
        "ABC xyz",
        "fonts/basic.ttf",
        fallback_fonts=(str(external_full),),
        materialize=False,
    )
    assert external_choice["font_file"].startswith("typography-media/fonts/")
    assert not (root / external_choice["font_file"]).exists()
    materialized = choose_font_for_text(
        root,
        "ABC xyz",
        "fonts/basic.ttf",
        fallback_fonts=(str(external_full),),
        materialize=True,
    )
    assert (root / materialized["font_file"]).is_file()
    assert materialized["imported_from"] == str(external_full)
    assert materialized["coverage"]["font"]["path"] == materialized["font_file"]
    external_plan = _make_font(
        tmp_path / "external-plan.ttf", "ABC abc XYZ xyz Q", family="Plan Sans"
    )

    style = TitleStyle(
        name="Signature",
        size=0.07,
        color="#FFE9A8",
        weight="bold",
        align="left",
        leading=1.1,
        font_file="fonts/basic.ttf",
    )
    saved = save_title_style(root, style)
    assert saved["style"]["color"] == "#FFE9A8"
    listing = load_title_styles(root)
    assert listing["count"] == 1 and "Signature" in listing["styles"]
    assert get_title_style(root, "Signature") == style
    with pytest.raises(FileExistsError):
        save_title_style(root, style, overwrite=False)
    with pytest.raises(ValueError):
        get_title_style(root, "Unknown")
    partial = save_title_style(root, {"name": "Partial", "color": "#123456"})
    assert partial["style"]["name"] == "Partial"
    assert {"font", "size", "weight", "align"} <= set(partial["defaults_filled"])
    assert get_title_style(root, "Partial").color == "#123456"

    store = Store(root / "project.osc.json")
    store.create(project)
    # Replace text on the closing card with unsupported glyphs first.
    text_request = TypographyRequest(
        action="replace_text",
        target={"clip": "title-closing", "line": 0},
        text="ABC xyz",
        require_coverage=True,
    )
    with pytest.raises(ValueError, match="coverage"):
        plan_typography(store.load(), root, text_request)
    fallback_request = TypographyRequest(
        action="replace_text",
        target={"clip": "title-closing", "line": 0},
        text="ABC xyz",
        font_file="fonts/basic.ttf",
        fallback_fonts=(str(external_plan),),
        require_coverage=True,
    )
    plan = plan_typography(store.load(), root, fallback_request)
    assert plan["changed"] is True
    assert plan["operations"][0]["op"] == "update_asset"
    assert plan["glyph_coverage"][0]["ok"] is True
    assert plan["glyph_coverage"][0]["fallback_used"] is True
    assert plan["glyph_coverage"][0]["font_file"].startswith("typography-media/fonts/")
    assert any(hint["action"] == "font_fallback" for hint in plan["hints"])
    assert not (root / plan["glyph_coverage"][0]["font_file"]).exists()
    result = apply_typography(store, fallback_request)
    assert result["applied"] is True and result["revision"] == 1
    saved_project = store.load()
    line = _line(saved_project, "title-closing-card")
    assert line.text == "ABC xyz"
    assert line.font_file.startswith("typography-media/fonts/")
    assert (root / line.font_file).is_file()
    assert _line(saved_project, "title-opening-card") == project.asset(
        "title-opening-card"
    ).card.lines[0]

    restyle_request = TypographyRequest(
        action="restyle",
        target={"clip": "title-opening", "line": 0},
        style_ref="Signature",
    )
    restyled = apply_typography(store, restyle_request)
    assert restyled["applied"] is True and restyled["revision"] == 2
    after = store.load()
    opening_line = _line(after, "title-opening-card")
    assert opening_line.size == 0.07
    assert opening_line.color == "#FFE9A8"
    assert opening_line.weight == "bold" and opening_line.align == "left"
    assert opening_line.leading == 1.1 and opening_line.font_file == "fonts/basic.ttf"
    assert _line(after, "title-closing-card").weight == "regular"

    missing_plan = plan_typography(
        after,
        root,
        TypographyRequest(
            action="restyle",
            target={"clip": "title-closing", "line": 0},
            style=TitleStyle(name="StillMissing", size=0.06, font_file="fonts/basic.ttf"),
            require_coverage=False,
        ),
    )
    assert missing_plan["glyph_coverage"][0]["ok"] is False
    assert missing_plan["warnings"]
    with pytest.raises(ValueError, match="coverage"):
        plan_typography(
            after,
            root,
            TypographyRequest(
                action="restyle",
                target={"clip": "title-closing", "line": 0},
                style=TitleStyle(
                    name="StillMissing", size=0.06, font_file="fonts/basic.ttf"
                ),
                require_coverage=True,
            ),
        )
    caption_request = TypographyRequest(
        action="restyle",
        target={"cue": "cue-close"},
        style=TitleStyle(
            name="Base",
            size=0.1,
            color="#FFFFFF",
            weight="bold",
            align="center",
            font_file="fonts/basic.ttf",
        ),
    )
    caption_plan = plan_typography(after, root, caption_request)
    assert caption_plan["changed"] is True
    assert any(c["path"].endswith("/cues/cue-close/style") for c in caption_plan["proposed_changes"])
    caption_apply = apply_typography(store, caption_request)
    assert caption_apply["applied"] is True
    captioned = store.load()
    by_id = {cue.id: cue.style for cue in captioned.sequence("main").cues}
    assert by_id["cue-open"] == "Base" and by_id["cue-close"] != "Base"
    styles = {style.name: style for style in captioned.sequence("main").styles}
    derived = styles[by_id["cue-close"]]
    assert derived.bold is True and derived.size == 18
    assert derived.font_file == "fonts/basic.ttf"
    assert styles["Base"] == project.sequence("main").styles[0]
    json.dumps(caption_plan)
    # The requested style record has to be chosen from style or style_ref.
    with pytest.raises(ValidationError):
        TypographyRequest(action="restyle", target={"cue": "cue-open"})


def test_svg_requirements_cache_fallback_and_previews(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    _fonts(root)
    markup = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 40'>"
        "<title>Brush</title>"
        "<defs><filter id='paper'><feTurbulence/></filter>"
        "<linearGradient id='g'><stop stop-color='#FFAA00'/>"
        "<stop stop-color='#00AA00'/></linearGradient></defs>"
        "<rect x='2' y='2' width='96' height='36' fill='url(#g)' "
        "filter='url(#paper)'/></svg>"
    )
    requirements = svg_requirements(markup)
    assert requirements["kind"] == "svg_requirements"
    assert requirements["complete"] is False
    assert requirements["drawable"] is True and requirements["partial"] is True
    assert requirements["external_required"] is True
    assert "filter" in requirements["stripped_attributes"]
    assert "text" not in requirements["unsupported_elements"]
    assert requirements["gradient_fallbacks"][0]["replacement"] == "#FFAA00"
    assert any("external SVG rasterizer" in item for item in requirements["requirements"])
    text_only = svg_requirements(
        "<svg xmlns='http://www.w3.org/2000/svg'><text x='0' y='10'>Hi</text></svg>"
    )
    assert text_only["drawable"] is False and text_only["partial"] is False
    with pytest.raises(ValueError, match="document type"):
        svg_requirements("<!DOCTYPE svg><svg xmlns='http://www.w3.org/2000/svg'/>")
    with pytest.raises(ValueError, match="svg root"):
        svg_requirements("<div/>")

    status = rasterizer_status()
    assert status["builtin"]["engine"] == "builtin-svg/1"
    assert status["builtin"]["available"] is True
    assert "rect" in status["builtin"]["supports"]
    assert "never downloads" in status["external"]["policy"]
    assert status["durable_fallback"] == "builtin-partial"
    assert "rsvg-convert" in status["external"]["detected"]

    first = rasterize_svg(root, markup, 120, 60)
    assert first["cache_hit"] is False
    assert (first["width"], first["height"]) == (120, 60)
    cache_file = Path(first["cache_file"])
    assert cache_file.is_file() and cache_file.parent.name == "raster"
    assert str(cache_file).startswith(str(root / ".osc" / "editorial"))
    with Image.open(cache_file) as image:
        assert image.size == (120, 60) and image.mode == "RGBA"
        pixels = np.asarray(image)
    assert pixels[30, 60, 3] == 255
    assert pixels[30, 60, 0] > 200 and pixels[30, 60, 1] > 120
    assert first["png_sha256"] == hashlib.sha256(cache_file.read_bytes()).hexdigest()
    second = rasterize_svg(root, markup, 120, 60)
    assert second["cache_hit"] is True
    assert second["cache_key"] == first["cache_key"]
    assert second["png_sha256"] == first["png_sha256"]
    scaled = rasterize_svg(root, markup, 120, 60, scale=2)
    assert scaled["cache_hit"] is False
    assert (scaled["width"], scaled["height"]) == (240, 120)
    assert scaled["cache_key"] != first["cache_key"]
    refreshed = rasterize_svg(root, markup, 120, 60, refresh=True)
    assert refreshed["cache_hit"] is False
    cache_file.write_bytes(b"corrupt")
    rebuilt = rasterize_svg(root, markup, 120, 60)
    assert rebuilt["cache_hit"] is False
    with Image.open(cache_file) as image:
        assert image.size == (120, 60)
    with pytest.raises(ValueError):
        rasterize_svg(root, markup, 0, 60)
    with pytest.raises(ValueError):
        rasterize_svg(
            root,
            "<svg xmlns='http://www.w3.org/2000/svg'><text x='0' y='1'>x</text></svg>",
            50,
            50,
        )

    svg_file = root / "art.svg"
    svg_file.write_text(markup, encoding="utf8")
    materialized = materialize_svg(
        root,
        "svg-title",
        "art.svg",
        width=160,
        height=64,
        label="Brush Title",
        source_text="Brush Closing",
    )
    assert materialized["master"]["path"] == "art.svg"
    assert materialized["master"]["copied"] is False
    assert materialized["master"]["preserved"] is True
    asset_model = materialized["asset_model"]
    assert asset_model.kind == "image" and asset_model.info.alpha is True
    assert asset_model.path.startswith("typography-media/")
    assert (root / asset_model.path).is_file()
    assert materialized["entry"]["master"]["sha256"] == hashlib.sha256(
        svg_file.read_bytes()
    ).hexdigest()
    inline = materialize_svg(
        root,
        "svg-inline",
        svg_markup=markup,
        width=100,
        height=40,
        source_text="Inline",
    )
    assert inline["master"]["copied"] is True
    assert inline["master"]["path"].startswith("typography-media/")
    assert (root / inline["master"]["path"]).is_file()
    state = json.loads((root / ".osc" / "editorial" / "typography.json").read_text())
    assert "svg-title" in state["assets"] and "svg-inline" in state["assets"]

    card_asset = _card("preview-card", "ABC abc " * 12)
    sequence = Sequence(
        id="main",
        width=320,
        height=180,
        fps=30,
        styles=(
            Style(
                name="Base",
                font="Editorial Sans",
                font_file="fonts/basic.ttf",
                size=12,
            ),
        ),
        cues=(
            Cue(
                id="cue-1",
                span=dict(start=0, end=20),
                text="ABC",
                style="Base",
            ),
        ),
        tracks=(
            Track(
                id="Titles",
                kind="video",
                clips=(
                    Clip(
                        id="title",
                        asset="preview-card",
                        span=FrameRange(start=0, end=30),
                        picture=Picture(x=0.5, y=0.55, scale=1.0),
                    ),
                    Clip(
                        id="art-title",
                        asset="svg-title",
                        span=FrameRange(start=30, end=60),
                        picture=Picture(x=0.5, y=0.5, scale=1.0),
                    ),
                ),
            ),
        ),
    )
    project = Project(assets=(card_asset, asset_model), sequences=(sequence,))
    listed = find_typography(project, root, kind="art")
    assert listed["count"] == 1
    art_row = listed["objects"][0]
    assert art_row["clip"] == "art-title"
    assert art_row["classification"] == "vector_typography"
    assert art_row["master"]["path"] == "art.svg"
    assert find_typography(project, root, search="Brush Title")["count"] == 1
    assert find_typography(project, root, frame=5, kind="card")["count"] == 1
    assert find_typography(project, root, clip="title")["objects"][0]["text"].startswith(
        "ABC abc"
    )

    preview_dir = root / "previews"
    aspects = [("16:9", 320, 180), ("9:16", 180, 320), ("1:1", 200, 200)]
    preview = preview_typography(
        project,
        root,
        {"clip": "title"},
        aspects=aspects,
        output_dir=preview_dir,
        overwrite=True,
    )
    assert preview["kind"] == "typography_preview"
    assert [row["aspect"] for row in preview["aspects"]] == ["16:9", "9:16", "1:1"]
    assert preview["target"]["clip"] == "title"
    for row in preview["aspects"]:
        output = Path(row["output"])
        assert output.is_file()
        with Image.open(output) as image:
            assert image.size == (row["width"], row["height"])
        assert row["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
        assert row["glyph_coverage"][0]["ok"] is True
        assert row["glyph_coverage"][0]["font_file"] == "fonts/basic.ttf"
        assert row["overflow"] is True and row["overflow_lines"] == [0]
        assert row["cache"]["kind"] == "card-raster"
    with pytest.raises(FileExistsError):
        preview_typography(
            project,
            root,
            {"clip": "title"},
            aspects=[("1:1", 200, 200)],
            output_dir=preview_dir,
        )
    repeated = preview_typography(
        project,
        root,
        {"clip": "title"},
        aspects=aspects,
        output_dir=preview_dir,
        overwrite=True,
    )
    assert [row["sha256"] for row in repeated["aspects"]] == [
        row["sha256"] for row in preview["aspects"]
    ]

    art_dir = root / "art-previews"
    art_preview = preview_typography(
        project,
        root,
        {"clip": "art-title"},
        aspects=[("16:9", 160, 90), ("9:16", 90, 160)],
        output_dir=art_dir,
        overwrite=True,
    )
    assert all(Path(row["output"]).is_file() for row in art_preview["aspects"])
    assert all(row["cache"]["kind"] == "svg-raster" for row in art_preview["aspects"])
    assert art_preview["target"]["master"]["path"] == "art.svg"
    cached_preview = preview_typography(
        project,
        root,
        {"clip": "art-title"},
        aspects=[("16:9", 160, 90), ("9:16", 90, 160)],
        output_dir=art_dir,
        overwrite=True,
    )
    assert all(row["cache"]["cache_hit"] is True for row in cached_preview["aspects"])
    plain_art = Asset(
        id="plain-art",
        kind="image",
        path="media/art.png",
        info=MediaInfo(width=80, height=40, alpha=True, fingerprint="art-sha"),
    )
    plain_seq = sequence.model_copy(
        update={
            "tracks": (
                sequence.tracks[0].model_copy(
                    update={
                        "clips": (
                            sequence.tracks[0].clips[0],
                            Clip(
                                id="plain",
                                asset="plain-art",
                                span=FrameRange(start=60, end=80),
                            ),
                        )
                    }
                ),
            )
        }
    )
    plain_project = Project(assets=(card_asset, asset_model, plain_art), sequences=(plain_seq,))
    with pytest.raises(ValueError, match="master"):
        preview_typography(
            plain_project, root, {"clip": "plain"}, output_dir=root / "plain-out"
        )


def test_scoped_title_edits_ownership_and_ambiguity(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    project = _typography_project(
        root, extra_card=True, caption_emphasis=True, shared=True
    )
    external = _make_font(tmp_path / "external.ttf", "ABC abc XYZ xyz OpenScissors")
    store = Store(root / "project.osc.json")
    store.create(project)

    # Shared card asset: restyling opening clones only that clip's asset.
    style = TitleStyle(
        name="Accent",
        size=0.08,
        color="#FFDD88",
        weight="bold",
        align="right",
        leading=1.0,
        font_file=str(external),
    )
    restyle = TypographyRequest(
        action="restyle",
        target={"clip": "title-opening"},
        style=style,
        label="Opening accent",
    )
    plan = plan_typography(store.load(), root, restyle)
    assert plan["changed"] is True
    assert [op["op"] for op in plan["operations"]] == ["register", "replace"]
    clone_asset = next(
        change["after"]
        for change in plan["proposed_changes"]
        if change["path"].startswith("assets/")
    )
    clone_id = next(
        path.split("/")[1]
        for path in plan["generated_paths"]
        if path.startswith("assets/")
    )
    assert clone_id != "title-opening-card" and clone_id.startswith(
        "title-opening-card-title-"
    )
    assert clone_asset["id"] == clone_id and clone_asset["card"]["lines"][0]["size"] == 0.08
    assert clone_asset["card"]["lines"][0]["color"] == "#FFDD88"
    assert clone_asset["card"]["lines"][0]["font_file"].startswith(
        "typography-media/fonts/"
    )
    assert not (root / clone_asset["card"]["lines"][0]["font_file"]).exists()
    result = apply_typography(store, restyle)
    assert result["applied"] is True and result["revision"] == 1
    after = store.load()
    clips = {
        clip.id: clip for track in after.sequence("main").tracks for clip in track.clips
    }
    assert clips["title-opening"].asset == clone_id
    assert clips["opening-dup"].asset == "title-opening-card"
    assert clips["title-closing"].asset == "title-closing-card"
    line = _line(after, clone_id)
    assert line.font_file.startswith("typography-media/fonts/")
    assert (root / line.font_file).is_file()
    assert line.color == "#FFDD88" and line.weight == "bold" and line.align == "right"
    assert _line(after, "title-opening-card").size == 0.06
    assert _line(after, "shared-card").size == 0.06
    repeated = apply_typography(store, restyle)
    assert repeated["applied"] is False and store.load().revision == 1

    # The other card asset stays untouched by scoped text replacement.
    shared_text = TypographyRequest(
        action="replace_text",
        target={"clip": "shared-signature-close"},
        text="Only Closing",
        label="Closing text",
    )
    shared_plan = plan_typography(after, root, shared_text)
    assert shared_plan["changed"] is True
    sign_paths = [change["path"] for change in shared_plan["proposed_changes"]]
    assert any(
        path == "sequences/main/tracks/Signatures/clips/shared-signature-close/asset"
        for path in sign_paths
    )
    assert all(
        "shared-text-card/card/lines" not in path for path in sign_paths
    )
    shared_result = apply_typography(store, shared_text)
    assert shared_result["applied"] is True and shared_result["revision"] == 2
    text_project = store.load()
    clips = {
        clip.id: clip for track in text_project.sequence("main").tracks for clip in track.clips
    }
    assert clips["shared-signature-open"].asset == "shared-card"
    cloned_text_asset = clips["shared-signature-close"].asset
    assert cloned_text_asset != "shared-text-card"
    assert cloned_text_asset.startswith("shared-text-card-title-")
    assert _line(text_project, "shared-text-card").text == "Shared Text"
    assert _line(text_project, cloned_text_asset).text == "Only Closing"
    # Manual edits to the cloned asset survive reapply and reset by descendant pattern.
    clone = text_project.asset(cloned_text_asset)
    manual = clone.model_copy(
        update={
            "card": clone.card.model_copy(
                update={
                    "lines": (
                        clone.card.lines[0].model_copy(update={"text": "Manual Text"}),
                    )
                }
            )
        }
    )
    store.commit(UpdateAsset(asset=manual), expected=2)
    preserved = apply_typography(store, shared_text, expected=3)
    assert preserved["applied"] is False and preserved["revision"] == 3
    assert preserved["manual_overrides"]
    assert _line(store.load(), cloned_text_asset).text == "Manual Text"
    reset = apply_typography(store, shared_text, reset=["card/lines"], expected=3)
    assert reset["applied"] is True and reset["revision"] == 4
    assert reset["reset"] == [f"assets/{cloned_text_asset}"]
    assert _line(store.load(), cloned_text_asset).text == "Only Closing"

    # Move only the closing clip; opening keeps its position, and reapply is idempotent.
    move = TypographyRequest(
        action="move", target={"clip": "title-closing"}, dx=0.05, dy=0.01
    )
    moved = apply_typography(store, move, expected=4)
    assert moved["applied"] is True and moved["revision"] == 5
    moved_project = store.load()
    clips = {
        clip.id: clip for track in moved_project.sequence("main").tracks for clip in track.clips
    }
    assert clips["title-opening"].picture.x == 0.32
    assert clips["title-closing"].picture.x == pytest.approx(0.73)
    assert clips["title-closing"].picture.y == pytest.approx(0.55)
    again = apply_typography(store, move, expected=5)
    assert again["applied"] is False and store.load().revision == 5
    store.commit(
        Visual(
            track="Titles",
            clip_id="title-closing",
            settings=clips["title-closing"].picture.model_copy(update={"x": 0.61}),
        ),
        expected=5,
    )
    preserved_move = apply_typography(store, move, expected=6)
    assert preserved_move["applied"] is False
    assert preserved_move["manual_overrides"][0]["current"] == 0.61
    reset_move = apply_typography(store, move, reset=["picture/x"], expected=6)
    assert reset_move["applied"] is True and reset_move["revision"] == 7
    assert reset_move["reset"] == [
        "sequences/main/tracks/Titles/clips/title-closing/picture/x"
    ]
    assert next(
        clip
        for track in store.load().sequence("main").tracks
        for clip in track.clips
        if clip.id == "title-closing"
    ).picture.x == pytest.approx(0.73)

    # Standalone SVG asset scope updates both clips using the image asset in place.
    svg_a = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'>"
        "<rect width='10' height='10' fill='#00FF00'/></svg>"
    )
    scope_asset = TypographyRequest(
        action="replace_art",
        target={"clip": "brush-opening"},
        svg_markup=svg_a,
        scope="asset",
        label="Shared brush",
    )
    asset_result = apply_typography(store, scope_asset, expected=7)
    assert asset_result["applied"] is True and asset_result["revision"] == 8
    asset_project = store.load()
    assert asset_project.asset("title-art").path.startswith("typography-media/")
    assert all(
        clip.asset == "title-art"
        for track in asset_project.sequence("main").tracks
        if track.id == "Brush"
        for clip in track.clips
    )
    assert asset_result["svg"]["master"]["path"].startswith("typography-media/")

    # Clip scope replaces the closing brush with a preserved SVG master and PNG.
    svg_b = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 20 10'>"
        "<defs><filter id='grain'><feTurbulence/></filter></defs>"
        "<rect x='1' y='1' width='18' height='8' fill='#FF8800' "
        "filter='url(#grain)'/></svg>"
    )
    closing_art = TypographyRequest(
        action="replace_art",
        target={"clip": "brush-closing"},
        svg_markup=svg_b,
        label="Closing Brush",
    )
    dry = apply_typography(store, closing_art, dry_run=True, expected=8)
    assert dry["applied"] is False and dry["revision"] == 8
    assert not (root / dry["svg"]["master"]["path"]).exists()
    assert dry["warnings"]
    art_result = apply_typography(store, closing_art, expected=8)
    assert art_result["applied"] is True and art_result["revision"] == 9
    art_project = store.load()
    brush = {
        clip.id: clip for track in art_project.sequence("main").tracks if track.id == "Brush" for clip in track.clips
    }
    assert brush["brush-opening"].asset == "title-art"
    assert brush["brush-closing"].asset.startswith("title-art-art-")
    new_asset = art_project.asset(brush["brush-closing"].asset)
    assert new_asset.kind == "image" and new_asset.path.startswith("typography-media/")
    assert (root / new_asset.path).is_file()
    master = root / art_result["svg"]["master"]["path"]
    assert master.is_file() and master.read_text() == svg_b
    listed = find_typography(art_project, root, kind="art", clip="brush-closing")
    assert listed["count"] == 1
    assert listed["objects"][0]["classification"] == "vector_typography"
    assert listed["objects"][0]["label"] == "Closing Brush"
    assert listed["objects"][0]["master"]["path"] == art_result["svg"]["master"]["path"]
    again_art = apply_typography(store, closing_art, expected=9)
    assert again_art["applied"] is False and store.load().revision == 9

    # Caption font replacement is isolated to the targeted cue's base style.
    caption_text = TypographyRequest(
        action="replace_text",
        target={"cue": "cue-open"},
        text="ABC abc XYZ",
        font_file="fonts/full.ttf",
    )
    caption_result = apply_typography(store, caption_text, expected=9)
    assert caption_result["applied"] is True and caption_result["revision"] == 10
    caption_project = store.load()
    cues = {cue.id: cue for cue in caption_project.sequence("main").cues}
    assert cues["cue-open"].text == "ABC abc XYZ"
    assert cues["cue-open"].style != "Base"
    assert cues["cue-close"].style == "Base" and cues["cue-emph"].style == "Base"
    touched_style = next(
        style for style in caption_project.sequence("main").styles if style.name == cues["cue-open"].style
    )
    assert touched_style.font_file == "fonts/full.ttf"
    base_style = next(
        style for style in caption_project.sequence("main").styles if style.name == "Base"
    )
    assert base_style.font_file == "fonts/basic.ttf"

    # Ambiguous and unsupported requests fail without mutating the project.
    with pytest.raises(ValueError, match="Ambiguous"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(
                action="move", target={"search": "Shared"}, dx=0.01
            ),
        )
    with pytest.raises(ValueError, match="No typography objects"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(action="move", target={"clip": "missing"}, dx=0.01),
        )
    with pytest.raises(ValueError, match="does not support target kinds"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(action="move", target={"cue": "cue-close"}, dx=0.01),
        )
    with pytest.raises(ValueError, match="shorter than an emphasized run"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(
                action="replace_text", target={"cue": "cue-emph"}, text="Hi"
            ),
        )
    with pytest.raises(ValueError, match="does not accept style"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(
                action="replace_text",
                target={"cue": "cue-close"},
                text="Fine",
                style=TitleStyle(name="Nope"),
            ),
        )
    with pytest.raises(ConflictError):
        apply_typography(store, move, expected=1)
    with pytest.raises(ValueError, match="does not support target kinds"):
        plan_typography(
            caption_project,
            root,
            TypographyRequest(
                action="replace_art",
                target={"cue": "cue-close"},
                svg_markup=svg_a,
            ),
        )
    with pytest.raises(ValueError):
        TypographyRequest(action="replace_art", target={"clip": "title-opening"})
    assert store.load().revision == 10


def test_typography_cli_and_mcp_surfaces(tmp_path):
    import asyncio
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from openscissors import cli
    from openscissors.editorial_cli import _parse_aspects
    from openscissors.editorial_cli import execute as editorial_execute

    assert _parse_aspects(["16:9:640x360", "16x9:320x180"]) == [
        {"name": "16:9", "width": 640, "height": 360},
        {"name": "16x9", "width": 320, "height": 180},
    ]
    with pytest.raises(ValueError):
        _parse_aspects(["16:9"])
    with pytest.raises(ValueError):
        _parse_aspects(["16:9:0x360"])

    root = tmp_path / "project"
    root.mkdir()
    project = _typography_project(root)
    style = TitleStyle(
        name="Signature",
        size=0.07,
        color="#FFE9A8",
        weight="bold",
        align="left",
        leading=1.1,
        font_file="fonts/basic.ttf",
    )
    save_title_style(root, style)
    store = Store(root / "project.osc.json")
    store.create(project)

    class Args:
        command = "typography"
        typography_action = "find"
        sequence = "main"
        kind = "card"
        search = "Closing"
        clip = None
        frame = None
        region = None

    found = editorial_execute(store, Args())
    assert found["count"] == 1 and found["objects"][0]["text"] == "Closing Signature"
    assert cli._parser().parse_args(["typography", "find"]).command == "typography"

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(store.path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(
            read, write
        ) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            query = await call(
                "query", kind="typography", options={"action": "find", "object_kind": "card"}
            )
            assert query["count"] == 2 and query["revision"] == 0
            listing = await call("query", kind="typography", options={"action": "styles"})
            assert listing["count"] == 1 and "Signature" in listing["styles"]
            shown = await call(
                "query", kind="typography", options={"action": "get_style", "name": "Signature"}
            )
            assert shown["color"] == "#FFE9A8"
            coverage = await call(
                "query",
                kind="typography",
                options={
                    "action": "coverage",
                    "text": "ABC",
                    "font_file": "fonts/basic.ttf",
                },
            )
            assert coverage["ok"] is True
            status = await call(
                "query", kind="typography", options={"action": "rasterizer_status"}
            )
            assert "builtin" in status
            mapped = await call(
                "query",
                kind="moments",
                options={"action": "at", "frame": 5, "track": "Titles"},
            )
            assert mapped["count"] == 1 and mapped["revision"] == 0
            cut = await call(
                "query",
                kind="moments",
                options={"action": "cut", "frame": 5, "before": 1, "after": 1},
            )
            assert cut["kind"] == "cut_neighborhood"

            request = {
                "action": "restyle",
                "target": {"clip": "title-opening"},
                "style_ref": "Signature",
            }
            dry = await call(
                "edit",
                action="typography",
                request=request,
                dry_run=True,
            )
            assert dry["dry_run"] is True and dry["applied"] is False
            assert dry["projected_revision"] == 1
            applied = await call(
                "edit",
                action="typography",
                request=request,
                expected_revision=0,
            )
            assert applied["applied"] is True and applied["revision"] == 1
            assert _line(store.load(), "title-opening-card").color == "#FFE9A8"
            invalid = await session.call_tool(
                "edit",
                {
                    "action": "typography",
                    "request": request,
                    "operations": [],
                    "component": "title",
                },
            )
            assert invalid.isError

            escaped = await session.call_tool(
                "inspect",
                {
                    "diagnostic": "editorial",
                    "options": {
                        "action": "typography_preview",
                        "target": {"clip": "title-closing"},
                        "output_dir": "../outside",
                    },
                },
            )
            assert escaped.isError
            preview = await call(
                "inspect",
                diagnostic="editorial",
                options={
                    "action": "typography_preview",
                    "target": {"clip": "title-closing"},
                    "output_dir": "typography-previews",
                    "aspects": [
                        {"name": "16:9", "width": 160, "height": 90},
                        {"name": "1:1", "width": 90, "height": 90},
                    ],
                    "overwrite": True,
                },
            )
            assert len(preview["aspects"]) == 2
            assert all(Path(row["output"]).is_file() for row in preview["aspects"])
            assert store.load().revision == 1

    asyncio.run(exercise())
