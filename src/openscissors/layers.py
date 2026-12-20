"""Native still, solid and card assets rasterized to reusable RGBA buffers."""

import hashlib
import json
import os
from collections import OrderedDict
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .colors import rgba
from .model import Asset

MAX_BUFFERS = 64
MAX_DIGEST_ENTRIES = 512
_BUFFERS: OrderedDict[str, np.ndarray] = OrderedDict()
_DIGESTS: OrderedDict[tuple, str] = OrderedDict()


def content_digest(path: Path | str) -> str:
    """Return a SHA-256 digest of a file's bytes, memoized per file identity.

    The memo key includes inode and ctime alongside size and mtime so content
    rewritten in place with restored mtime/size still invalidates the digest,
    while repeated lookups for untouched files stay cheap within a session.
    """
    path = Path(path)
    resolved = str(path.resolve())
    stat = path.stat()
    key = (
        resolved,
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )
    cached = _DIGESTS.get(key)
    if cached is not None:
        _DIGESTS.move_to_end(key)
        return cached
    with path.open("rb") as handle:
        current = os.fstat(handle.fileno())
        key = (
            resolved,
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        )
        cached = _DIGESTS.get(key)
        if cached is not None:
            _DIGESTS.move_to_end(key)
            return cached
        value = hashlib.file_digest(handle, "sha256").hexdigest()
    _DIGESTS[key] = value
    while len(_DIGESTS) > MAX_DIGEST_ENTRIES:
        _DIGESTS.popitem(last=False)
    return value


def _font(line, pixels: int, root: Path):
    if line.font_file:
        path = (root / line.font_file).resolve(strict=True)
        try:
            return ImageFont.truetype(str(path), pixels)
        except OSError as exc:
            raise ValueError(f"Invalid card font: {line.font_file}") from exc
    names = (
        ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf")
        if line.weight == "bold"
        else ("DejaVuSans.ttf",)
    )
    for name in names:
        try:
            return ImageFont.truetype(name, pixels)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=pixels)
    except TypeError:
        return ImageFont.load_default()


def _key(asset: Asset, width: int, height: int, root: Path) -> tuple:
    if asset.kind == "image":
        path = (root / asset.path).resolve(strict=True)
        return ("image", str(path), content_digest(path))
    if asset.kind == "solid":
        return ("solid", asset.solid, width, height)
    if asset.kind == "card":
        fonts = []
        for line in asset.card.lines:
            if line.font_file:
                path = (root / line.font_file).resolve(strict=True)
                fonts.append((str(path), content_digest(path)))
        return (
            "card",
            asset.card.model_dump_json(),
            width,
            height,
            json.dumps(fonts),
        )
    raise ValueError(f"Asset {asset.id} is not a native still, solid or card")


def raster_signature(asset: Asset, width: int, height: int, root: Path | str) -> str:
    """Content-addressed digest for preview cache keys."""
    payload = json.dumps(_key(asset, width, height, Path(root)))
    return hashlib.sha256(payload.encode()).hexdigest()


def _load_image(asset: Asset, root: Path) -> np.ndarray:
    path = (root / asset.path).resolve(strict=True)
    with Image.open(path) as image:
        if getattr(image, "n_frames", 1) != 1:
            raise ValueError("Animated images are not still assets; convert to video first")
        image = ImageOps.exif_transpose(image).convert("RGBA")
        return np.asarray(image).copy()


def _raster_card(asset: Asset, width: int, height: int, root: Path) -> np.ndarray:
    card = asset.card
    if width <= 0 or height <= 0:
        raise ValueError("Card buffers need positive dimensions")
    canvas = np.zeros((height, width, 4), np.uint8)
    x, y, box_width, box_height = card.box
    left = min(width - 1, max(0, round(x * width)))
    top = min(height - 1, max(0, round(y * height)))
    panel_width = min(width - left, max(1, round(box_width * width)))
    panel_height = min(height - top, max(1, round(box_height * height)))
    if panel_width <= 0 or panel_height <= 0:
        return canvas
    scale = 2
    big_width, big_height = panel_width * scale, panel_height * scale
    radius = min(
        round(card.radius * min(width, height) * scale),
        big_width // 2,
        big_height // 2,
    )
    mask_image = Image.new("L", (big_width, big_height), 0)
    mask_draw = ImageDraw.Draw(mask_image)
    if radius:
        mask_draw.rounded_rectangle(
            (0, 0, big_width - 1, big_height - 1), radius=radius, fill=255
        )
    else:
        mask_draw.rectangle((0, 0, big_width - 1, big_height - 1), fill=255)
    mask = np.asarray(mask_image)
    if card.gradient is not None:
        first = np.array(rgba(card.gradient[0]), np.float32)
        second = np.array(rgba(card.gradient[1]), np.float32)
        ramp = np.linspace(0, 1, big_height, dtype=np.float32)[:, None, None]
        pixels = np.asarray(first * (1 - ramp) + second * ramp + 0.5, np.uint8)
        pixels = np.broadcast_to(pixels, (big_height, big_width, 4)).copy()
    else:
        pixels = np.empty((big_height, big_width, 4), np.uint8)
        pixels[:] = rgba(card.fill)
    pixels[:, :, 3] = (pixels[:, :, 3].astype(np.uint16) * mask // 255).astype(np.uint8)
    panel = Image.fromarray(pixels, "RGBA")
    if card.border_width and rgba(card.border)[3]:
        border = Image.new("RGBA", (big_width, big_height), (0, 0, 0, 0))
        border_draw = ImageDraw.Draw(border)
        border_width = max(1, round(card.border_width * min(width, height) * scale))
        border_draw.rounded_rectangle(
            (0, 0, big_width - 1, big_height - 1),
            radius=radius,
            outline=rgba(card.border),
            width=border_width,
        )
        panel = Image.alpha_composite(panel, border)
    if card.lines:
        text = Image.new("RGBA", (big_width, big_height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(text)
        padding = round(card.padding * min(width, height) * scale)
        inner_left, inner_right = padding, big_width - padding
        cursor = padding
        for item in card.lines:
            pixels_text = max(1, round(item.size * min(width, height) * scale))
            font = _font(item, pixels_text, root)
            advance = max(1, round(pixels_text * item.leading))
            for text_line in item.text.split("\n"):
                if text_line:
                    box = draw.textbbox((0, 0), text_line, font=font)
                    line_width = box[2] - box[0]
                    if item.align == "center":
                        origin = (inner_left + inner_right - line_width) / 2 - box[0]
                    elif item.align == "right":
                        origin = inner_right - box[2]
                    else:
                        origin = inner_left - box[0]
                    draw.text(
                        (origin, cursor - box[1]),
                        text_line,
                        font=font,
                        fill=rgba(item.color),
                    )
                cursor += advance
        clipped = np.asarray(text).copy()
        clipped[:, :, 3] = (
            clipped[:, :, 3].astype(np.uint16) * mask // 255
        ).astype(np.uint8)
        panel = Image.alpha_composite(panel, Image.fromarray(clipped, "RGBA"))
    if scale != 1:
        panel = panel.resize((panel_width, panel_height), Image.Resampling.LANCZOS)
    canvas[top : top + panel_height, left : left + panel_width] = np.asarray(panel)
    return canvas


def _build(asset: Asset, width: int, height: int, root: Path) -> np.ndarray:
    if asset.kind == "image":
        return _load_image(asset, root)
    if asset.kind == "solid":
        pixels = np.empty((height, width, 4), np.uint8)
        pixels[:] = rgba(asset.solid)
        return pixels
    return _raster_card(asset, width, height, root)


def rasterize(
    asset: Asset, width: int, height: int, root: Path | str
) -> np.ndarray:
    """Return a cached RGBA buffer; callers must treat the array as read-only."""
    root = Path(root)
    key = json.dumps(_key(asset, width, height, root))
    cached = _BUFFERS.get(key)
    if cached is not None:
        _BUFFERS.move_to_end(key)
        return cached
    buffer = _build(asset, width, height, root)
    _BUFFERS[key] = buffer
    while len(_BUFFERS) > MAX_BUFFERS:
        _BUFFERS.popitem(last=False)
    return buffer
