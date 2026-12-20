"""SDR compositing using OpenCV primitives and trilinear .cube lookup."""

import math
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .colors import rgba
from .effects import Grade, Picture
from .layers import content_digest


@lru_cache(maxsize=8)
def _lut(path, digest):
    size = 0
    values = []
    for line in path.read_text(encoding="utf8").splitlines():
        fields = line.split("#")[0].split()
        if not fields or fields[0] == "TITLE":
            continue
        if fields[0] == "LUT_3D_SIZE":
            size = int(fields[1])
        elif fields[0] in ("DOMAIN_MIN", "DOMAIN_MAX"):
            if list(map(float, fields[1:])) != [float(fields[0] == "DOMAIN_MAX")] * 3:
                raise ValueError("Only normalized LUT domains are supported")
        else:
            values.extend(map(float, fields))
    if not 2 <= size <= 65 or len(values) != size**3 * 3:
        raise ValueError("Expected a 2–65 point RGB .cube LUT")
    return ImageFilter.Color3DLUT(size, values)


_NEUTRAL = Grade()
_DEFAULT = Picture()


@lru_cache(maxsize=256)
def _table(g, exposure):
    ramp = np.arange(256, dtype=np.float32)[:, None] / 255
    values = (ramp + (1 - ramp) * g.lift) * g.gain * 2**exposure
    values = (
        values * [1 + g.temperature * 0.25, 1 - g.tint * 0.25, 1 - g.temperature * 0.25]
        + g.offset
    )
    values = (values.clip(0) ** (1 / np.array(g.gamma)) - 0.5) * g.contrast + 0.5
    if g.curve:
        values = np.interp(values, *zip(*g.curve, strict=True))
    for i, curve in enumerate((g.red_curve, g.green_curve, g.blue_curve)):
        if curve:
            values[:, i] = np.interp(values[:, i], *zip(*curve, strict=True))
    return np.uint8(values.clip(0, 1) * 255).reshape(256, 1, 3)


def grade(image, g, root, exposure, saturation):
    if g == _NEUTRAL and exposure == 0 and saturation == 1:
        return image
    rgb = cv2.LUT(image, _table(g, exposure))
    if saturation != 1:
        mono = cv2.cvtColor(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), cv2.COLOR_GRAY2RGB)
        rgb = cv2.addWeighted(mono, 1 - saturation, rgb, saturation, 0)
    if g.hue:
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        hsv[:, :, 0] = (hsv[:, :, 0].astype(np.int16) + round(g.hue / 2)) % 180
        rgb = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    if g.shadows != "#00000000" or g.highlights != "#00000000":
        luminance = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        for tone, weight in ((g.shadows, (1 - luminance) ** 2), (g.highlights, luminance**2)):
            *color, alpha = rgba(tone)
            if alpha:
                rgb = _mix(rgb, np.full_like(rgb, color), weight * (alpha / 255))
    if g.colorize != "#00000000":
        *color, alpha = rgba(g.colorize)
        if alpha:
            table = np.arange(256)[:, None] * (1 - alpha / 255) + np.array(color) * (
                alpha / 255
            )
            rgb = cv2.LUT(rgb, np.uint8(table + 0.5).reshape(256, 1, 3))
    if g.lut:
        path = root / g.lut
        rgb = np.asarray(Image.fromarray(rgb).filter(_lut(path, content_digest(path))))
    return rgb


def _mix(a, b, alpha):
    if np.ndim(alpha) == 0:
        return cv2.addWeighted(a, 1 - float(alpha), b, float(alpha), 0)
    return cv2.blendLinear(a, b, 1 - alpha, alpha)


@lru_cache(maxsize=1)
def _linear_tables():
    ramp = np.arange(256, dtype=np.float32) / 255
    linear = np.where(ramp <= 0.04045, ramp / 12.92, ((ramp + 0.055) / 1.055) ** 2.4)
    return linear.astype(np.float32), ramp


def _mix_linear(a, b, alpha):
    """Blend in linear light, returning display-encoded 8-bit pixels."""
    to_linear, display = _linear_tables()
    left = to_linear[a]
    right = to_linear[b]
    if isinstance(alpha, np.ndarray):
        weight = alpha[:, :, None] if alpha.ndim == 2 else alpha
        mixed = left * (1 - weight) + right * weight
    else:
        if alpha <= 0:
            return a.copy()
        if alpha >= 1:
            return b.copy()
        mixed = left * (1 - np.float32(alpha)) + right * np.float32(alpha)
    encoded = np.where(
        mixed <= 0.0031308,
        mixed * 12.92,
        1.055 * np.power(np.maximum(mixed, 0), 1 / 2.4) - 0.055,
    )
    return np.uint8(np.clip(encoded * 255 + 0.5, 0, 255))


@lru_cache(maxsize=64)
def _rounded_mask(height, width, fraction):
    radius = fraction * min(height, width)
    if radius <= 0:
        return np.ones((height, width), np.float32)
    scale = 4 if height * width <= 1_000_000 else 2
    mask = Image.new("L", (width * scale, height * scale), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=round(radius * scale),
        fill=255,
    )
    resized = mask.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(resized, np.float32) / 255


def _inset(base, image, matrix, opacity):
    """Downscale onto an integer-aligned rectangle with the same affine sampling grid."""
    h, w = base.shape[:2]
    sh, sw = image.shape[:2]
    sx, sy = matrix[0, 0], matrix[1, 1]
    if sx > 1 or sy > 1:
        return None
    rect = matrix[0, 2], matrix[1, 2], sx * sw, sy * sh
    x, y, dw, dh = map(round, rect)
    if any(abs(v - round(v)) > 1e-8 for v in rect) or not dw or not dh:
        return None
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + dw), min(h, y + dh)
    if x0 >= x1 or y0 >= y1:
        return base
    if sx == sy == 1:
        patch = image[y0 - y : y1 - y, x0 - x : x1 - x]
    else:
        local = matrix.copy()
        local[:, 2] -= [x0, y0]
        patch = cv2.warpAffine(
            image, local, (x1 - x0, y1 - y0), borderMode=cv2.BORDER_REPLICATE
        )
    if opacity != 1:
        patch = _mix(base[y0:y1, x0:x1], patch, opacity)
    if (x0, y0, x1, y1) == (0, 0, w, h):
        return patch
    result = base.copy()
    result[y0:y1, x0:x1] = patch
    return result


def _optical(image, p, n):
    if p.halation:
        height, width = image.shape[:2]
        luma = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        span = max(1e-6, 1 - p.halation_threshold)
        mask = np.clip((luma - p.halation_threshold) / span, 0, 1) ** 2
        bright = image.astype(np.float32) * mask[:, :, None]
        sigma = max(0.5, p.halation_radius * min(height, width))
        glow = cv2.GaussianBlur(bright, (0, 0), sigma)
        glow = np.clip(
            glow * np.float32([1.0, 0.35, 0.15]) * np.float32(p.halation), 0, 255
        )
        image = np.uint8(
            np.clip(
                255 - (255 - image.astype(np.float32)) * (255 - glow) / 255 + 0.5,
                0,
                255,
            )
        )
    if p.diffusion:
        height, width = image.shape[:2]
        sigma = max(0.1, p.diffusion_radius * min(height, width))
        image = _mix(image, cv2.GaussianBlur(image, (0, 0), sigma), p.diffusion)
    if p.grain:
        height, width = image.shape[:2]
        seed = (int(p.grain_seed) * 1000003 + int(n) * 7919) & 0xFFFFFFFF
        noise = np.random.default_rng(seed).normal(
            0.0, p.grain * 255.0, (height, width)
        )
        image = np.uint8(
            np.clip(image.astype(np.float32) + noise[:, :, None] + 0.5, 0, 255)
        )
    return image


def layer(base, src, p, n, root):
    h, w = base.shape[:2]
    sh, sw = src.shape[:2]
    has_alpha = src.shape[2] == 4
    if not has_alpha and p == _DEFAULT and (sh, sw) == (h, w):
        return src
    left, t, r, b = p.crop
    src = src[int(t * sh) : int(b * sh), int(left * sw) : int(r * sw)]
    if not src.size:
        raise ValueError("Crop is smaller than a pixel")
    sh, sw = src.shape[:2]

    if has_alpha:
        matte_channel = src[:, :, 3]
        src = cv2.cvtColor(src, cv2.COLOR_RGBA2RGB)

    def value(k):
        return p.at(k, n, getattr(p, k))

    g = p.grade
    image = grade(
        src, g, root, p.at("exposure", n, g.exposure), p.at("saturation", n, g.saturation)
    )
    image = _optical(image, p, n)
    sx, sy = w / sw, h / sh
    if p.fit != "stretch":
        sx = sy = (min if p.fit == "contain" else max)(sx, sy)
    matrix = cv2.getRotationMatrix2D((0, 0), value("rotation"), value("scale"))
    matrix[:, :2] *= [sx, sy]
    matrix[:, 2] = [w * value("x"), h * value("y")] - matrix[:, :2] @ [sw / 2, sh / 2]
    opacity = value("opacity")
    if not opacity:
        return base
    if (
        not (
            has_alpha
            or p.chroma
            or p.mask
            or p.corners
            or value("rotation")
            or p.corner_radius
            or p.blur
            or p.drop_shadow
            or p.grain
            or p.halation
            or p.diffusion
        )
        and p.blend == "normal"
    ):
        patch = _inset(base, image, matrix, opacity)
        if patch is not None:
            return patch
    alpha = (
        matte_channel.astype(np.float32) * (opacity / 255)
        if has_alpha
        else np.full((sh, sw), opacity, np.float32)
    )
    if p.corner_radius:
        alpha *= _rounded_mask(sh, sw, p.corner_radius)
    if p.chroma:
        key = (
            np.float32(rgba(p.chroma)[:3]) / 255
            if isinstance(p.chroma, str)
            else np.float32(p.chroma)
        )
        dist = np.linalg.norm(src.astype(np.float32) / 255 - key, axis=2)
        alpha *= np.clip((dist - p.tolerance) * 12, 0, 1)
    if m := p.mask:
        matte = np.zeros_like(alpha)
        x, y = round(p.at("mask_x", n, m.x) * sw), round(p.at("mask_y", n, m.y) * sh)
        mask_width = p.at("mask_w", n, m.width)
        mask_height = p.at("mask_h", n, m.height)
        a, b = max(0, round(sw * mask_width / 2)), max(0, round(sh * mask_height / 2))
        if m.shape == "ellipse":
            cv2.ellipse(matte, (x, y), (a, b), 0, 0, 360, 1, -1)
        else:
            cv2.rectangle(matte, (x - a, y - b), (x + a, y + b), 1, -1)
        if m.feather:
            matte = cv2.GaussianBlur(matte, (0, 0), max(0.1, m.feather * min(sh, sw) / 4))
        if m.invert:
            matte = 1 - matte
        if m.action == "clip":
            alpha *= matte
        elif m.action == "blur":
            image = _mix(image, cv2.GaussianBlur(image, (0, 0), m.radius), matte)
        else:
            image = _mix(src, image, matte)
    if p.corners:
        matrix = cv2.getPerspectiveTransform(
            np.float32([[0, 0], [sw, 0], [sw, sh], [0, sh]]),
            np.float32(p.corners) * np.float32([w, h]),
        )
    transform = cv2.warpPerspective if p.corners else cv2.warpAffine
    if (
        has_alpha
        and not p.corners
        and np.array_equal(matrix, [[1, 0, 0], [0, 1, 0]])
        and (sh, sw) == (h, w)
    ):
        pass
    elif has_alpha:
        # Interpolate premultiplied RGB to avoid dark fringes around transparent artwork.
        premult = image.astype(np.float32) * alpha[:, :, None]
        alpha = transform(alpha, matrix, (w, h))
        rgb = transform(premult, matrix, (w, h))
        image = np.uint8(np.clip(rgb / np.maximum(alpha[:, :, None], 1e-6) + 0.5, 0, 255))
    else:
        image = transform(image, matrix, (w, h), borderMode=cv2.BORDER_REPLICATE)
        alpha = transform(alpha, matrix, (w, h))
    if p.blur:
        sigma = p.blur * min(h, w)
        premult = image.astype(np.float32) * alpha[:, :, None]
        premult = cv2.GaussianBlur(premult, (0, 0), sigma)
        alpha = cv2.GaussianBlur(alpha, (0, 0), sigma)
        image = np.uint8(
            np.clip(premult / np.maximum(alpha[:, :, None], 1e-6) + 0.5, 0, 255)
        )
    if shadow := p.drop_shadow:
        shifted = cv2.warpAffine(
            alpha,
            np.float32(
                [[1, 0, shadow.offset[0] * w], [0, 1, shadow.offset[1] * h]]
            ),
            (w, h),
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        if shadow.blur:
            shifted = cv2.GaussianBlur(shifted, (0, 0), shadow.blur * min(h, w))
        *tone, shadow_alpha = rgba(shadow.color)
        base = _mix(
            base,
            np.full_like(base, tone),
            shifted * (shadow_alpha / 255),
        )
    if p.blend == "multiply":
        image = cv2.multiply(base, image, scale=1 / 255)
    elif p.blend == "screen":
        image = 255 - cv2.multiply(255 - base, 255 - image, scale=1 / 255)
    elif p.blend == "add":
        image = cv2.add(base, image)
    return _mix(base, image, alpha)


def _axis_transition(a, b, kind, t, feather, mix, vertical=False):
    height, width = a.shape[:2]
    if vertical:
        a = np.transpose(a, (1, 0, 2)).copy()
        b = np.transpose(b, (1, 0, 2)).copy()
    height, width = a.shape[:2]
    cut = round(t * width)
    if not feather:
        if kind == "push":
            result = np.concatenate((a[:, cut:], b[:, :cut]), axis=1)
        else:
            result = np.concatenate((b[:, :cut], a[:, cut:]), axis=1)
    elif cut <= 0:
        result = a.copy()
    elif cut >= width:
        result = b.copy()
    else:
        soft = feather * min(height, width)
        x = np.arange(width, dtype=np.float32)[None, :]
        if kind == "wipe":
            mask = np.clip((cut - x) / soft + 0.5, 0, 1)
            mask = np.broadcast_to(mask, (height, width)).astype(np.float32).copy()
            result = mix(a, b, mask)
        else:
            seam = width - cut
            shifted_a = np.roll(a, -cut, axis=1)
            shifted_b = np.roll(b, seam, axis=1)
            mask = np.clip((x - seam) / soft + 0.5, 0, 1)
            mask = np.broadcast_to(mask, (height, width)).astype(np.float32).copy()
            result = mix(shifted_a, shifted_b, mask)
    if vertical:
        return np.transpose(result, (1, 0, 2)).copy()
    return result


def transition(
    a,
    b,
    kind,
    t,
    color="#000000",
    *,
    feather=0.0,
    blend="display",
    direction="left-to-right",
    motion_blur=0.0,
):
    mix = _mix_linear if blend == "linear" else _mix
    if kind == "dip":
        return mix(np.full_like(a, rgba(color)[:3]), a if t < 0.5 else b, abs(2 * t - 1))
    if kind == "luma":
        mask = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        return mix(a, b, np.clip((mask + 1.2 * t - 1) * 5, 0, 1))
    if kind in ("wipe", "push"):
        if motion_blur:
            if kind != "push":
                raise ValueError("Transition motion blur applies to push transitions")
            height, width = a.shape[:2]
            amount = round(
                motion_blur
                * min(height, width)
                * max(0.0, min(1.0, math.sin(math.pi * t)))
            )
            if amount > 1:
                kernel = amount if amount % 2 else amount + 1
                vertical_blur = direction in ("top-to-bottom", "bottom-to-top")
                axes = (1, kernel) if vertical_blur else (kernel, 1)
                a = cv2.blur(a, axes)
                b = cv2.blur(b, axes)
        if direction not in (
            "left-to-right",
            "right-to-left",
            "top-to-bottom",
            "bottom-to-top",
        ):
            raise ValueError(f"Unsupported transition direction: {direction}")
        reverse = direction in ("right-to-left", "bottom-to-top")
        vertical = direction in ("top-to-bottom", "bottom-to-top")
        source_a, source_b = a, b
        if reverse:
            axis = 0 if vertical else 1
            source_a = np.flip(a, axis=axis).copy()
            source_b = np.flip(b, axis=axis).copy()
        result = _axis_transition(
            source_a, source_b, kind, t, feather, mix, vertical=vertical
        )
        if reverse:
            result = np.flip(result, axis=0 if vertical else 1).copy()
        return result
    return mix(a, b, t)
