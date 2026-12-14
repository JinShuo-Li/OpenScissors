"""SDR compositing using OpenCV primitives and trilinear .cube lookup."""

from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageFilter

from .colors import rgba
from .effects import Grade, Picture


@lru_cache(maxsize=8)
def _lut(path, stamp):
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


def grade(image, g, root, exposure, saturation):
    if g == Grade() and exposure == 0 and saturation == 1:
        return image
    ramp = np.arange(256, dtype=np.float32)[:, None] / 255
    values = (ramp + (1 - ramp) * g.lift) * g.gain * 2**exposure
    values = (
        values * [1 + g.temperature * 0.25, 1 - g.tint * 0.25, 1 - g.temperature * 0.25]
        + g.offset
    )
    values = (values.clip(0) ** (1 / np.array(g.gamma)) - 0.5) * g.contrast + 0.5
    if g.curve:
        values = np.interp(values, *zip(*g.curve, strict=True))
    rgb = cv2.LUT(image, np.uint8(values.clip(0, 1) * 255).reshape(256, 1, 3))
    if saturation != 1:
        mono = cv2.cvtColor(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), cv2.COLOR_GRAY2RGB)
        rgb = cv2.addWeighted(mono, 1 - saturation, rgb, saturation, 0)
    if g.hue:
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        hsv[:, :, 0] = (hsv[:, :, 0].astype(np.int16) + round(g.hue / 2)) % 180
        rgb = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    if g.colorize != "transparent":
        r, green, b, alpha = rgba(g.colorize)
        rgb = cv2.addWeighted(
            rgb, 1 - alpha / 255, np.full_like(rgb, (r, green, b)), alpha / 255, 0
        )
    if g.lut:
        path = root / g.lut
        rgb = np.asarray(Image.fromarray(rgb).filter(_lut(path, path.stat().st_mtime_ns)))
    return rgb


def _mix(a, b, alpha):
    if isinstance(alpha, float):
        return cv2.addWeighted(a, 1 - alpha, b, alpha, 0)
    return cv2.blendLinear(a, b, 1 - alpha, alpha)


def layer(base, src, p, n, root):
    h, w = base.shape[:2]
    sh, sw = src.shape[:2]
    if p == Picture() and (sh, sw) == (h, w):
        return src
    left, t, r, b = p.crop
    src = src[int(t * sh) : int(b * sh), int(left * sw) : int(r * sw)]
    if not src.size:
        raise ValueError("Crop is smaller than a pixel")
    sh, sw = src.shape[:2]

    def value(k):
        return p.at(k, n, getattr(p, k))

    g = p.grade
    image = grade(
        src, g, root, p.at("exposure", n, g.exposure), p.at("saturation", n, g.saturation)
    )
    alpha = np.full((sh, sw), value("opacity"), np.float32)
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
        a, b = round(sw * m.width / 2), round(sh * m.height / 2)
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
    sx, sy = w / sw, h / sh
    if p.fit != "stretch":
        sx = sy = (min if p.fit == "contain" else max)(sx, sy)
    matrix = cv2.getRotationMatrix2D((0, 0), value("rotation"), value("scale"))
    matrix[:, :2] *= [sx, sy]
    matrix[:, 2] = [w * value("x"), h * value("y")] - matrix[:, :2] @ [sw / 2, sh / 2]
    if p.corners:
        matrix = cv2.getPerspectiveTransform(
            np.float32([[0, 0], [sw, 0], [sw, sh], [0, sh]]),
            np.float32(p.corners) * np.float32([w, h]),
        )
    transform = cv2.warpPerspective if p.corners else cv2.warpAffine
    image = transform(image, matrix, (w, h), borderMode=cv2.BORDER_REPLICATE)
    alpha = transform(alpha, matrix, (w, h))
    if p.blend == "multiply":
        image = cv2.multiply(base, image, scale=1 / 255)
    elif p.blend == "screen":
        image = 255 - cv2.multiply(255 - base, 255 - image, scale=1 / 255)
    elif p.blend == "add":
        image = cv2.add(base, image)
    return _mix(base, image, alpha)


def transition(a, b, kind, t, color="#000000"):
    if kind == "dip":
        return _mix(np.full_like(a, rgba(color)[:3]), a if t < 0.5 else b, abs(2 * t - 1))
    if kind == "luma":
        mask = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        return _mix(a, b, np.clip((mask + 1.2 * t - 1) * 5, 0, 1))
    if kind in ("wipe", "push"):
        cut = round(t * a.shape[1])
        if kind == "push":
            return np.concatenate((a[:, cut:], b[:, :cut]), axis=1)
        return np.concatenate((b[:, :cut], a[:, cut:]), axis=1)
    return _mix(a, b, t)
