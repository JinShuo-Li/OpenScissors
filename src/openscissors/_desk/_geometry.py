"""Coordinate-space transforms and geometry mapping for the review desk."""

from __future__ import annotations

import math

from ._constants import SPACES


def _finite(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _positive_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _as_size(size, label: str) -> tuple[int, int]:
    if not isinstance(size, (tuple, list)) or len(size) != 2:
        raise ValueError(f"{label} must be a (width, height) pair")
    return _positive_int(size[0], f"{label} width"), _positive_int(
        size[1], f"{label} height"
    )


def _rect_values(rect, label: str) -> dict:
    if not isinstance(rect, dict):
        raise ValueError(f"{label} must be an object")
    required = ("x", "y", "width", "height")
    missing = [name for name in required if name not in rect]
    if missing:
        raise ValueError(f"{label} is missing: " + ", ".join(missing))
    extra = sorted(set(rect) - set(required))
    if extra:
        raise ValueError(f"{label} has unknown field(s): " + ", ".join(extra))
    x = _finite(rect["x"], f"{label}.x")
    y = _finite(rect["y"], f"{label}.y")
    width = _finite(rect["width"], f"{label}.width")
    height = _finite(rect["height"], f"{label}.height")
    if width <= 0 or height <= 0:
        raise ValueError(f"{label} must have positive width and height")
    return {"x": x, "y": y, "width": width, "height": height}


def _normalized_rect(rect, label: str = "geometry") -> dict:
    values = _rect_values(rect, label)
    eps = 1e-9
    x, y, width, height = (
        values["x"],
        values["y"],
        values["width"],
        values["height"],
    )
    if x < -eps or y < -eps or x + width > 1 + eps or y + height > 1 + eps:
        raise ValueError(f"{label} must lie inside normalized bounds [0, 1]")
    x0 = 0.0 if x < 0 else x
    y0 = 0.0 if y < 0 else y
    x1 = 1.0 if x + width > 1 else x + width
    y1 = 1.0 if y + height > 1 else y + height
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ValueError(f"{label} must have positive area")
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def _pixel_rect(rect, width: int, height: int, label: str = "rect") -> dict:
    values = _rect_values(rect, label)
    eps = 1e-6 * max(width, height) + 1e-9
    x, y, w, h = values["x"], values["y"], values["width"], values["height"]
    if x < -eps or y < -eps or x + w > width + eps or y + h > height + eps:
        raise ValueError(
            f"{label} must lie inside pixel bounds [0, {width}] x [0, {height}]"
        )
    x0 = 0.0 if x < 0 else x
    y0 = 0.0 if y < 0 else y
    x1 = float(width) if x + w > width else x + w
    y1 = float(height) if y + h > height else y + h
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ValueError(f"{label} must have positive area")
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def pixel_to_normalized(rect, width: int, height: int) -> dict:
    """Convert a rectangle in pixels on a width x height frame to [0, 1]."""
    w = _positive_int(width, "width")
    h = _positive_int(height, "height")
    values = _pixel_rect(rect, w, h)
    return {
        "x": values["x"] / w,
        "y": values["y"] / h,
        "width": values["width"] / w,
        "height": values["height"] / h,
    }


def normalized_to_pixel(rect, width: int, height: int) -> dict:
    """Convert a normalized rectangle to pixels on a width x height frame."""
    w = _positive_int(width, "width")
    h = _positive_int(height, "height")
    values = _normalized_rect(rect)
    return {
        "x": values["x"] * w,
        "y": values["y"] * h,
        "width": values["width"] * w,
        "height": values["height"] * h,
    }


def proxy_scale(rect, from_size, to_size) -> dict:
    """Rescale a pixel rectangle from one proxy frame size to another."""
    from_w, from_h = _as_size(from_size, "from_size")
    to_w, to_h = _as_size(to_size, "to_size")
    normalized = pixel_to_normalized(rect, from_w, from_h)
    return normalized_to_pixel(normalized, to_w, to_h)


def _crop_tuple(crop) -> tuple[float, float, float, float]:
    if crop is None:
        return (0.0, 0.0, 1.0, 1.0)
    if not isinstance(crop, (tuple, list)) or len(crop) != 4:
        raise ValueError("crop must have four normalized edges")
    left, top, right, bottom = (
        _finite(value, f"crop[{index}]") for index, value in enumerate(crop)
    )
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(
            "crop edges must satisfy 0 <= left < right <= 1 and 0 <= top < bottom <= 1"
        )
    return (left, top, right, bottom)


def _point_pair(value, label: str) -> tuple[float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(f"{label} must be an (x, y) pair")
    return _finite(value[0], f"{label} x"), _finite(value[1], f"{label} y")


def _fit_scales(canvas_size, source_size, crop, fit: str) -> tuple[float, float]:
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    frame_w = sw * (right - left)
    frame_h = sh * (bottom - top)
    scale_x = cw / frame_w
    scale_y = ch / frame_h
    if fit == "contain":
        value = min(scale_x, scale_y)
        return value, value
    if fit == "cover":
        value = max(scale_x, scale_y)
        return value, value
    if fit == "stretch":
        return scale_x, scale_y
    raise ValueError("fit must be contain, cover or stretch")


def _forward_picture(
    point,
    canvas_size,
    source_size,
    crop,
    rotation: float,
    scale: float,
    fit: str,
    position,
):
    """Mirror composite.layer's affine placement (source_norm -> canvas_norm)."""
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    center_x = (left + right) * 0.5
    center_y = (top + bottom) * 0.5
    u = (point[0] - center_x) * sw
    v = (point[1] - center_y) * sh
    scale_x, scale_y = _fit_scales(canvas_size, source_size, crop, fit)
    theta = math.radians(rotation)
    alpha = scale * math.cos(theta)
    beta = scale * math.sin(theta)
    m00 = alpha * scale_x
    m01 = beta * scale_y
    m10 = -beta * scale_x
    m11 = alpha * scale_y
    dx = m00 * u + m01 * v
    dy = m10 * u + m11 * v
    canvas_x = cw * position[0] + dx
    canvas_y = ch * position[1] + dy
    return canvas_x / cw, canvas_y / ch


def _inverse_picture(
    point,
    canvas_size,
    source_size,
    crop,
    rotation: float,
    scale: float,
    fit: str,
    position,
):
    cw, ch = canvas_size
    sw, sh = source_size
    left, top, right, bottom = crop
    center_x = (left + right) * 0.5
    center_y = (top + bottom) * 0.5
    scale_x, scale_y = _fit_scales(canvas_size, source_size, crop, fit)
    theta = math.radians(rotation)
    alpha = scale * math.cos(theta)
    beta = scale * math.sin(theta)
    m00 = alpha * scale_x
    m01 = beta * scale_y
    m10 = -beta * scale_x
    m11 = alpha * scale_y
    det = m00 * m11 - m01 * m10
    if abs(det) < 1e-12:
        raise ValueError("Coordinate transform is degenerate")
    canvas_x = point[0] * cw - cw * position[0]
    canvas_y = point[1] * ch - ch * position[1]
    u = (m11 * canvas_x - m01 * canvas_y) / det
    v = (-m10 * canvas_x + m00 * canvas_y) / det
    return center_x + u / sw, center_y + v / sh


def reframe_window(source_size, canvas_size, *, center=(0.5, 0.5)) -> dict:
    """Largest source-normalized window that matches the canvas aspect ratio.

    This is the vertical (or horizontal) reframing window: mapping it onto the
    full canvas preserves the picture without stretching.
    """
    sw, sh = _as_size(source_size, "source_size")
    cw, ch = _as_size(canvas_size, "canvas_size")
    center_x, center_y = _point_pair(center, "center")
    source_aspect = sw / sh
    canvas_aspect = cw / ch
    if canvas_aspect >= source_aspect:
        width = 1.0
        height = source_aspect / canvas_aspect
    else:
        width = canvas_aspect / source_aspect
        height = 1.0
    x = min(max(center_x - width / 2, 0.0), 1.0 - width)
    y = min(max(center_y - height / 2, 0.0), 1.0 - height)
    return {"x": x, "y": y, "width": width, "height": height}


def _validate_space(space, label: str) -> str:
    if not isinstance(space, str) or space not in SPACES:
        raise ValueError(f"{label} must be one of: " + ", ".join(SPACES))
    return space


def _validate_transform(
    canvas_size,
    source_size,
    crop,
    rotation,
    scale,
    fit,
    position,
    reframe,
    *,
    needs_source: bool,
):
    canvas = _as_size(canvas_size, "canvas_size")
    source = _as_size(source_size, "source_size") if source_size is not None else None
    if needs_source and source is None:
        raise ValueError("source_size is required for source coordinates")
    crop_value = _crop_tuple(crop)
    rotation_value = _finite(rotation, "rotation")
    scale_value = _finite(scale, "scale")
    if scale_value <= 0:
        raise ValueError("scale must be positive")
    if fit not in ("contain", "cover", "stretch"):
        raise ValueError("fit must be contain, cover or stretch")
    position_value = _point_pair(position, "position")
    if reframe is not None:
        reframe_value = _normalized_rect(reframe, "reframe")
        if (
            crop_value != (0.0, 0.0, 1.0, 1.0)
            or abs(rotation_value) > 1e-12
            or abs(scale_value - 1.0) > 1e-12
            or fit != "contain"
            or abs(position_value[0] - 0.5) > 1e-12
            or abs(position_value[1] - 0.5) > 1e-12
        ):
            raise ValueError(
                "reframe cannot be combined with crop, rotation, scale, fit or position"
            )
    else:
        reframe_value = None
    return (
        canvas,
        source,
        crop_value,
        rotation_value,
        scale_value,
        fit,
        position_value,
        reframe_value,
    )


def map_point(
    point,
    *,
    from_space: str,
    to_space: str,
    canvas_size,
    source_size=None,
    crop=(0, 0, 1, 1),
    rotation: float = 0.0,
    scale: float = 1.0,
    fit: str = "contain",
    position=(0.5, 0.5),
    reframe=None,
) -> list[float]:
    """Map one point between canvas/source spaces preserving Picture placement.

    Spaces are ``canvas_norm``, ``canvas_px``, ``source_norm`` and
    ``source_px``. Normalized spaces use a top-left origin with x right and y
    down. ``rotation`` follows ``Picture.rotation`` (OpenCV's positive angle).
    ``reframe`` maps a normalized source window onto the full canvas and cannot
    be combined with crop, rotation, scale, fit or position overrides.
    """
    x, y = _point_pair(point, "point")
    _validate_space(from_space, "from_space")
    _validate_space(to_space, "to_space")
    needs_source = from_space.startswith("source") or to_space.startswith("source")
    (
        canvas,
        source,
        crop_value,
        rotation_value,
        scale_value,
        fit,
        position_value,
        reframe_value,
    ) = _validate_transform(
        canvas_size,
        source_size,
        crop,
        rotation,
        scale,
        fit,
        position,
        reframe,
        needs_source=needs_source,
    )
    cw, ch = canvas
    sw, sh = source if source is not None else (None, None)
    # First express the point in a normalized source or canvas space.
    if from_space == "canvas_px":
        x, y = x / cw, y / ch
        origin = "canvas_norm"
    elif from_space == "source_px":
        x, y = x / sw, y / sh
        origin = "source_norm"
    else:
        origin = from_space
    target_is_source = to_space.startswith("source")
    if origin == "canvas_norm" and target_is_source:
        if reframe_value is not None:
            x, y = (
                reframe_value["x"] + x * reframe_value["width"],
                reframe_value["y"] + y * reframe_value["height"],
            )
        else:
            x, y = _inverse_picture(
                (x, y),
                canvas,
                source,
                crop_value,
                rotation_value,
                scale_value,
                fit,
                position_value,
            )
    elif origin == "source_norm" and not target_is_source:
        if reframe_value is not None:
            x, y = (
                (x - reframe_value["x"]) / reframe_value["width"],
                (y - reframe_value["y"]) / reframe_value["height"],
            )
        else:
            x, y = _forward_picture(
                (x, y),
                canvas,
                source,
                crop_value,
                rotation_value,
                scale_value,
                fit,
                position_value,
            )
    if to_space == "canvas_px":
        x, y = x * cw, y * ch
    elif to_space == "source_px":
        x, y = x * sw, y * sh
    result = [x, y]
    if not all(math.isfinite(value) for value in result):
        raise ValueError("Coordinate transform produced a non-finite value")
    return result


def map_geometry(
    rect,
    *,
    from_space: str,
    to_space: str,
    canvas_size,
    source_size=None,
    crop=(0, 0, 1, 1),
    rotation: float = 0.0,
    scale: float = 1.0,
    fit: str = "contain",
    position=(0.5, 0.5),
    reframe=None,
) -> dict:
    """Transform an axis-aligned rectangle across spaces, crop and rotation.

    Returns ``{"space", "rect", "corners"}`` where ``rect`` is the axis-aligned
    bounding box of the transformed corners in ``to_space``.
    """
    _validate_space(from_space, "from_space")
    _validate_space(to_space, "to_space")
    canvas = _as_size(canvas_size, "canvas_size")
    source = _as_size(source_size, "source_size") if source_size is not None else None
    if from_space == "canvas_norm" or from_space == "source_norm":
        if from_space == "source_norm" and source is None:
            raise ValueError("source_size is required for source coordinates")
        values = _normalized_rect(rect, "rect")
    elif from_space == "canvas_px":
        values = _pixel_rect(rect, canvas[0], canvas[1], "rect")
    else:
        if source is None:
            raise ValueError("source_size is required for source coordinates")
        values = _pixel_rect(rect, source[0], source[1], "rect")
    x, y = values["x"], values["y"]
    width, height = values["width"], values["height"]
    source_arg = source if source is not None else None
    corners = [
        map_point(
            point,
            from_space=from_space,
            to_space=to_space,
            canvas_size=canvas,
            source_size=source_arg,
            crop=crop,
            rotation=rotation,
            scale=scale,
            fit=fit,
            position=position,
            reframe=reframe,
        )
        for point in (
            (x, y),
            (x + width, y),
            (x + width, y + height),
            (x, y + height),
        )
    ]
    xs = [point[0] for point in corners]
    ys = [point[1] for point in corners]
    return {
        "space": to_space,
        "rect": {
            "x": min(xs),
            "y": min(ys),
            "width": max(xs) - min(xs),
            "height": max(ys) - min(ys),
        },
        "corners": corners,
    }

