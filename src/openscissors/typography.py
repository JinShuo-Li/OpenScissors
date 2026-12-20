"""Replace typography while preserving SVG and font references.

Typography edits operate on ordinary project records (cards, caption cues,
styles and image assets) and keep vector masters and font files linked rather
than flattening them into picture.  SVG rasterization is content-addressed and
cached under ``.osc/editorial/raster`` with atomic writes.  Edits record owned
fields in ``.osc/editorial/typography.json`` so reapply preserves manual user
changes; saved title styles live in ``.osc/editorial/styles.json``.
"""

from ._typography._actions import apply_typography, plan_typography
from ._typography._assets import materialize_svg
from ._typography._catalog import get_title_style, load_title_styles, save_title_style
from ._typography._fonts import choose_font_for_text, glyph_coverage
from ._typography._models import (
    ENGINE,
    FONT_SUFFIXES,
    OWNED_STYLE_FIELDS,
    SVG_EFFECT_ELEMENTS,
    SVG_METADATA_TAGS,
    SVG_PAINT_ELEMENTS,
    SVG_SUPPORTED_TAGS,
    TitleStyle,
    TypographyRequest,
)
from ._typography._objects import TARGET_KEYS, find_typography
from ._typography._preview import DEFAULT_ASPECTS, preview_typography
from ._typography._svg import rasterize_svg, rasterizer_status, svg_requirements

__all__ = [
    "DEFAULT_ASPECTS",
    "ENGINE",
    "FONT_SUFFIXES",
    "OWNED_STYLE_FIELDS",
    "SVG_EFFECT_ELEMENTS",
    "SVG_METADATA_TAGS",
    "SVG_PAINT_ELEMENTS",
    "SVG_SUPPORTED_TAGS",
    "TARGET_KEYS",
    "TitleStyle",
    "TypographyRequest",
    "apply_typography",
    "choose_font_for_text",
    "find_typography",
    "get_title_style",
    "glyph_coverage",
    "load_title_styles",
    "materialize_svg",
    "plan_typography",
    "preview_typography",
    "rasterize_svg",
    "rasterizer_status",
    "save_title_style",
    "svg_requirements",
]
