"""Explicit managed color: documented transfer math, deterministic 3D LUTs and verification.

The compositor works in 8-bit RGB and applies a clip grade LUT through
``composite.grade``. Managed color therefore compiles an explicit input,
working-space and display transform into a legal ``.cube`` 3D LUT and applies it
as an ordinary ``Picture.grade.lut`` value. Metadata inspection never mutates a
project and never transforms pixels on its own.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

import numpy as np
from pydantic import Field, JsonValue, field_validator, model_validator

from .edit import Visual
from .edit import apply as apply_edit
from .effects import Grade, Picture
from .model import MediaInfo, Project
from .timing import Record

COLOR_ENGINE = "openscissors-color/1"
CUBE_FORMAT = "openscissors.color.cube/1"
MANIFEST_FORMAT = "openscissors.color.manifest/1"
INSPECT_FORMAT = "openscissors.color.inspect/1"
APPLY_FORMAT = "openscissors.color.apply/1"

Transfer = Literal[
    "linear",
    "srgb",
    "rec709",
    "gamma22",
    "gamma24",
    "slog3",
    "logc3",
    "pq",
    "hlg",
]
Primaries = Literal["srgb", "rec709", "rec2020", "sgamut3cine", "arriwide3"]
WorkingSpaceName = Literal["linear-rec709", "linear-rec2020"]
ToneMapOperator = Literal["clip", "reinhard", "filmic", "hable"]

TRANSFERS: tuple[str, ...] = (
    "linear",
    "srgb",
    "rec709",
    "gamma22",
    "gamma24",
    "slog3",
    "logc3",
    "pq",
    "hlg",
)
PRIMARIES: tuple[str, ...] = (
    "srgb",
    "rec709",
    "rec2020",
    "sgamut3cine",
    "arriwide3",
)
WORKING_SPACES: tuple[str, ...] = ("linear-rec709", "linear-rec2020")
TONE_MAP_OPERATORS: tuple[str, ...] = ("clip", "reinhard", "filmic", "hable")

LIMITATIONS: tuple[str, ...] = (
    "Float64 math is used only while building the LUT; rendering applies the "
    "3D LUT in 8-bit RGB through the existing compositor grade.lut stage.",
    "Inputs are 8-bit full-range code values; limited/video range and >8-bit "
    "source precision are not recovered automatically.",
    "No floating-point scene-linear intermediate frames and no ACES/OCIO "
    "engine are implemented; log, PQ and HLG behavior is limited to the "
    "documented transfer functions and D65 primaries matrices in this module.",
    "Tone mapping and primary conversion are per-channel and matrix "
    "approximations; out-of-gamut values are clipped and reported explicitly.",
)

# Chromaticity coordinates (x, y) and D65 white point.
_PRIMARIES_XY: dict[str, tuple[tuple[float, float], ...]] = {
    "srgb": ((0.640, 0.330), (0.300, 0.600), (0.150, 0.060), (0.3127, 0.3290)),
    "rec709": ((0.640, 0.330), (0.300, 0.600), (0.150, 0.060), (0.3127, 0.3290)),
    "rec2020": ((0.708, 0.292), (0.170, 0.797), (0.131, 0.046), (0.3127, 0.3290)),
    "sgamut3cine": (
        (0.766, 0.275),
        (0.225, 0.800),
        (0.089, -0.087),
        (0.3127, 0.3290),
    ),
    "arriwide3": (
        (0.684, 0.313),
        (0.221, 0.693),
        (0.086, 0.046),
        (0.3127, 0.3290),
    ),
}

_PQ_M1 = 2610.0 / 16384.0
_PQ_M2 = 2523.0 / 4096.0 * 128.0
_PQ_C1 = 3424.0 / 4096.0
_PQ_C2 = 2413.0 / 4096.0 * 32.0
_PQ_C3 = 2392.0 / 4096.0 * 32.0

_HLG_A = 0.17883277
_HLG_B = 1.0 - 4.0 * _HLG_A
_HLG_C = 0.5 - _HLG_A * math.log(4.0 * _HLG_A)

_SLOG3_BREAK_LINEAR = 0.01125
_SLOG3_BREAK_CODE = 171.2102946929
_SLOG3_BLACK_CODE = 95.0
_SLOG3_MID_CODE = 420.0
_SLOG3_SCALE = 261.5
_SLOG3_TOTAL = 1023.0
_SLOG3_DENOM = 0.19

_LOGC3_BREAK_LINEAR = 0.010591
_LOGC3_LOW_SLOPE = 5.367655
_LOGC3_LOW_OFFSET = 0.092809
_LOGC3_BREAK_CODE = (
    _LOGC3_LOW_SLOPE * _LOGC3_BREAK_LINEAR + _LOGC3_LOW_OFFSET
)
_LOGC3_OFFSET = 0.385537
_LOGC3_SCALE = 0.2471896
_LOGC3_GAIN = 5.555556
_LOGC3_BIAS = 0.052272


class ColorSpaceSpec(Record):
    """An explicit input color space encoded as full-range 8-bit code values."""

    transfer: Transfer = "srgb"
    primaries: Primaries = "rec709"
    range: str = Field(default="full")

    @field_validator("range")
    @classmethod
    def _full_range_only(cls, value: str) -> str:
        if value != "full":
            raise ValueError(
                "Only full-range 8-bit code values are supported; "
                "limited/video range is unsupported"
            )
        return value


class WorkingSpace(Record):
    """Explicit linear working space configuration."""

    name: WorkingSpaceName = "linear-rec709"
    transfer: Literal["linear"] = "linear"
    white_point: Literal["D65"] = "D65"

    @property
    def primaries(self) -> str:
        return "rec2020" if self.name == "linear-rec2020" else "rec709"


class ToneMap(Record):
    """Bounded scalar tone mapping applied per channel before display encoding."""

    operator: ToneMapOperator = "filmic"
    exposure_stops: float = Field(default=0.0, ge=-16.0, le=16.0)
    knee: float = Field(default=0.8, gt=0.0, lt=1.0)
    white_point: float = Field(default=4.0, gt=0.0, le=100.0)


class DisplayTransform(Record):
    """8-bit SDR display output and HDR reference scaling parameters."""

    primaries: Literal["rec709"] = "rec709"
    transfer: Literal["srgb", "rec709"] = "srgb"
    tone_map: ToneMap = ToneMap()
    reference_white_nits: float = Field(default=203.0, gt=0.0, le=10000.0)
    hlg_peak_nits: float = Field(default=1000.0, gt=0.0, le=10000.0)
    hlg_system_gamma: float = Field(default=1.2, gt=0.0, le=3.0)


class ColorTransformSpec(Record):
    """Versioned transform from an encoded source space to 8-bit SDR output."""

    version: Literal[1] = 1
    name: str = ""
    source: ColorSpaceSpec = ColorSpaceSpec()
    working: WorkingSpace = WorkingSpace()
    display: DisplayTransform = DisplayTransform()


class ClipAssignment(Record):
    """One clip/transform assignment for the managed-color apply helpers."""

    clip_id: str = Field(min_length=1)
    track: str | None = None
    transform: ColorTransformSpec = ColorTransformSpec()
    lut_size: int | None = Field(default=None, ge=2, le=65)
    overwrite_lut: bool = False

    @model_validator(mode="before")
    @classmethod
    def _preset_transform(cls, data):
        if isinstance(data, dict) and isinstance(data.get("transform"), str):
            return {
                **data,
                "transform": preset_transform(data["transform"]).model_dump(mode="json"),
            }
        return data


def _as_array(values) -> np.ndarray:
    array = np.asarray(values, dtype=np.float64)
    if not np.all(np.isfinite(array)):
        raise ValueError("Color values must be finite")
    return array


def transfer_decode(values, transfer: str) -> np.ndarray:
    """Decode normalized code values to linear light for one documented transfer."""
    if transfer not in TRANSFERS:
        raise ValueError(f"Unsupported transfer: {transfer}")
    value = _as_array(values)
    if transfer == "linear":
        return value.copy()
    if transfer == "srgb":
        return np.where(
            value <= 0.04045,
            value / 12.92,
            ((np.maximum(value, 0.0) + 0.055) / 1.055) ** 2.4,
        )
    if transfer == "rec709":
        return np.where(
            value < 0.081,
            value / 4.5,
            ((np.maximum(value, 0.0) + 0.099) / 1.099) ** (1.0 / 0.45),
        )
    if transfer == "gamma22":
        return np.maximum(value, 0.0) ** 2.2
    if transfer == "gamma24":
        return np.maximum(value, 0.0) ** 2.4
    if transfer == "slog3":
        code = value * _SLOG3_TOTAL
        high = 0.19 * 10.0 ** ((code - _SLOG3_MID_CODE) / _SLOG3_SCALE) - 0.01
        low = (
            (code - _SLOG3_BLACK_CODE)
            * _SLOG3_BREAK_LINEAR
            / (_SLOG3_BREAK_CODE - _SLOG3_BLACK_CODE)
        )
        return np.where(code >= _SLOG3_BREAK_CODE, high, low)
    if transfer == "logc3":
        high = (
            10.0 ** ((value - _LOGC3_OFFSET) / _LOGC3_SCALE) - _LOGC3_BIAS
        ) / _LOGC3_GAIN
        low = (value - _LOGC3_LOW_OFFSET) / _LOGC3_LOW_SLOPE
        return np.where(value >= _LOGC3_BREAK_CODE, high, low)
    if transfer == "pq":
        encoded = np.maximum(value, 0.0) ** (1.0 / _PQ_M2)
        numerator = np.maximum(encoded - _PQ_C1, 0.0)
        denominator = _PQ_C2 - _PQ_C3 * encoded
        return (numerator / np.maximum(denominator, 1e-30)) ** (1.0 / _PQ_M1)
    if transfer == "hlg":
        v = np.maximum(value, 0.0)
        low = v * v / 3.0
        high = (np.exp((v - _HLG_C) / _HLG_A) + _HLG_B) / 12.0
        return np.where(v <= 0.5, low, high)
    raise ValueError(f"Unsupported transfer: {transfer}")


def transfer_encode(values, transfer: str) -> np.ndarray:
    """Encode linear light into normalized code values for one documented transfer."""
    if transfer not in TRANSFERS:
        raise ValueError(f"Unsupported transfer: {transfer}")
    value = _as_array(values)
    if transfer == "linear":
        return value.copy()
    if transfer == "srgb":
        positive = np.maximum(value, 0.0)
        return np.where(
            positive <= 0.0031308,
            positive * 12.92,
            1.055 * positive ** (1.0 / 2.4) - 0.055,
        )
    if transfer == "rec709":
        positive = np.maximum(value, 0.0)
        return np.where(
            positive < 0.018,
            positive * 4.5,
            1.099 * positive**0.45 - 0.099,
        )
    if transfer == "gamma22":
        return np.maximum(value, 0.0) ** (1.0 / 2.2)
    if transfer == "gamma24":
        return np.maximum(value, 0.0) ** (1.0 / 2.4)
    if transfer == "slog3":
        high = (
            _SLOG3_MID_CODE
            + _SLOG3_SCALE
            * np.log10(np.maximum(value + 0.01, 1e-30) / _SLOG3_DENOM)
        )
        low = (
            value
            * (_SLOG3_BREAK_CODE - _SLOG3_BLACK_CODE)
            / _SLOG3_BREAK_LINEAR
            + _SLOG3_BLACK_CODE
        )
        code = np.where(value >= _SLOG3_BREAK_LINEAR, high, low)
        return code / _SLOG3_TOTAL
    if transfer == "logc3":
        high = (
            _LOGC3_SCALE
            * np.log10(np.maximum(_LOGC3_GAIN * value + _LOGC3_BIAS, 1e-30))
            + _LOGC3_OFFSET
        )
        low = _LOGC3_LOW_SLOPE * value + _LOGC3_LOW_OFFSET
        return np.where(value >= _LOGC3_BREAK_LINEAR, high, low)
    if transfer == "pq":
        positive = np.maximum(value, 0.0)
        powered = positive**_PQ_M1
        ratio = (_PQ_C1 + _PQ_C2 * powered) / (1.0 + _PQ_C3 * powered)
        return np.where(positive <= 0.0, 0.0, ratio**_PQ_M2)
    if transfer == "hlg":
        positive = np.maximum(value, 0.0)
        low = np.sqrt(3.0 * positive)
        argument = np.maximum(12.0 * positive - _HLG_B, 1e-30)
        high = _HLG_A * np.log(argument) + _HLG_C
        return np.where(positive <= 1.0 / 12.0, low, high)
    raise ValueError(f"Unsupported transfer: {transfer}")


@lru_cache(maxsize=32)
def _canonical_primaries(primaries: str) -> str:
    if primaries not in PRIMARIES:
        raise ValueError(f"Unsupported primaries: {primaries}")
    return "rec709" if primaries == "srgb" else primaries


@lru_cache(maxsize=64)
def _rgb_to_xyz(primaries: str) -> np.ndarray:
    key = _canonical_primaries(primaries)
    r, g, b, white = _PRIMARIES_XY[key]
    matrix = np.zeros((3, 3), dtype=np.float64)
    for column, (x, y) in enumerate((r, g, b)):
        if abs(y) < 1e-12:
            raise ValueError(f"Invalid primaries {primaries}: zero luminance axis")
        matrix[:, column] = (x / y, 1.0, (1.0 - x - y) / y)
    wx, wy = white
    white_xyz = np.array((wx / wy, 1.0, (1.0 - wx - wy) / wy), dtype=np.float64)
    scale = np.linalg.solve(matrix, white_xyz)
    return matrix * scale[None, :]


@lru_cache(maxsize=64)
def rgb_to_rgb_matrix(source: str, destination: str) -> np.ndarray:
    """Linear RGB conversion matrix between two supported D65 primary sets."""
    source_key = _canonical_primaries(source)
    destination_key = _canonical_primaries(destination)
    if source_key == destination_key:
        return np.eye(3, dtype=np.float64)
    matrix = np.linalg.inv(_rgb_to_xyz(destination_key)) @ _rgb_to_xyz(source_key)
    return matrix


@lru_cache(maxsize=16)
def _luma_weights(primaries: str) -> np.ndarray:
    return _rgb_to_xyz(primaries)[1].copy()


def _denominator(value: np.ndarray) -> np.ndarray:
    return np.where(np.abs(value) < 1e-12, 1e-12, value)


def apply_tone_map(linear: np.ndarray, tone_map: ToneMap) -> np.ndarray:
    """Apply the documented per-channel tone curve to working linear values."""
    value = np.maximum(_as_array(linear), 0.0)
    value = value * (2.0 ** tone_map.exposure_stops)
    operator = tone_map.operator
    if operator == "clip":
        return np.clip(value, 0.0, 1.0)
    if operator == "reinhard":
        return value / (1.0 + value)
    if operator == "filmic":
        knee = tone_map.knee
        shoulder = (1.0 - knee) * (
            1.0 - np.exp(-(value - knee) / (1.0 - knee))
        )
        return np.where(value <= knee, value, knee + shoulder)
    if operator == "hable":
        a, b, c, d, e, f = 0.15, 0.50, 0.10, 0.20, 0.02, 0.30

        def raw(v):
            numerator = v * (a * v + c * b) + d * e
            denominator = v * (a * v + b) + d * f
            return numerator / _denominator(denominator) - e / f

        white = float(raw(np.asarray(tone_map.white_point, dtype=np.float64)))
        if white <= 0:
            raise ValueError("Hable white_point produces a non-positive scale")
        mapped = np.maximum(raw(value), 0.0) / white
        return np.clip(mapped, 0.0, 1.0)
    raise ValueError(f"Unsupported tone map operator: {operator}")


def _grid(size: int) -> tuple[np.ndarray, np.ndarray]:
    if isinstance(size, bool) or not isinstance(size, int) or not 2 <= size <= 65:
        raise ValueError("LUT_3D_SIZE must be an integer between 2 and 65")
    index = np.linspace(0.0, 1.0, size, dtype=np.float64)
    blue, green, red = np.meshgrid(index, index, index, indexing="ij")
    inputs = np.stack((red, green, blue), axis=-1).reshape(-1, 3)
    return inputs, (red, green, blue)


def _evaluate_pipeline(
    spec: ColorTransformSpec,
    code: np.ndarray,
    *,
    count_stats: bool = False,
) -> tuple[np.ndarray, dict[str, JsonValue]]:
    flat = _as_array(code).reshape(-1, 3)
    source = spec.source
    linear = transfer_decode(flat, source.transfer)
    if source.transfer == "pq":
        linear = linear * (10000.0 / spec.display.reference_white_nits)
    elif source.transfer == "hlg":
        weights = _luma_weights(source.primaries)
        luma = linear @ weights
        gain = np.where(
            luma > 0.0,
            luma ** (spec.display.hlg_system_gamma - 1.0),
            0.0,
        )
        linear = linear * gain[:, None]
        linear = linear * (
            spec.display.hlg_peak_nits / spec.display.reference_white_nits
        )
    dark_before = np.any(linear < -1e-6, axis=1)
    linear = np.maximum(linear, 0.0)
    linear = linear @ rgb_to_rgb_matrix(source.primaries, spec.working.primaries).T
    pre_tone_peak = np.max(linear, axis=1)
    mapped = apply_tone_map(linear, spec.display.tone_map)
    display = mapped @ rgb_to_rgb_matrix(
        spec.working.primaries, spec.display.primaries
    ).T
    tolerance = 1e-6
    below = np.any(display < -tolerance, axis=1)
    above = np.any(display > 1.0 + tolerance, axis=1)
    gamut_clipped = below | above
    encoded = transfer_encode(np.clip(display, 0.0, 1.0), spec.display.transfer)
    encoded = np.clip(encoded, 0.0, 1.0)
    stats: dict[str, JsonValue] = {}
    if count_stats:
        total = int(len(flat))
        if spec.display.tone_map.operator == "clip":
            highlight_clipped = pre_tone_peak > 1.0 + tolerance
        else:
            highlight_clipped = np.zeros(total, dtype=bool)
        stats = {
            "grid_points": total,
            "gamut_clipped_points": int(gamut_clipped.sum()),
            "gamut_clipped_fraction": float(gamut_clipped.sum() / total),
            "below_gamut_points": int(below.sum()),
            "above_gamut_points": int(above.sum()),
            "highlight_clipped_points": int(highlight_clipped.sum()),
            "dark_input_points": int(dark_before.sum()),
            "pre_tone_peak_max": float(pre_tone_peak.max()) if total else 0.0,
        }
    return encoded.reshape(np.shape(code)), stats


def evaluate_transform(spec: ColorTransformSpec, code) -> np.ndarray:
    """Evaluate the exact documented float transform for normalized code values."""
    spec = ColorTransformSpec.model_validate(spec)
    array = np.asarray(code, dtype=np.float64)
    if array.shape[-1] != 3:
        raise ValueError("Expected a final axis of three RGB channels")
    output, _ = _evaluate_pipeline(spec, array, count_stats=False)
    return output


def spec_warnings(spec: ColorTransformSpec | dict) -> list[str]:
    """Report nonstandard or lossy choices without rejecting a valid transform."""
    spec = ColorTransformSpec.model_validate(spec)
    warnings: list[str] = []
    transfer = spec.source.transfer
    primaries = _canonical_primaries(spec.source.primaries)
    if transfer == "slog3" and primaries != "sgamut3cine":
        warnings.append(
            "S-Log3 is normally paired with S-Gamut3.Cine primaries; "
            f"got {spec.source.primaries}"
        )
    if transfer == "logc3" and primaries != "arriwide3":
        warnings.append(
            "ARRI LogC3 is normally paired with ARRI Wide Gamut 3 primaries; "
            f"got {spec.source.primaries}"
        )
    if transfer in ("pq", "hlg") and primaries != "rec2020":
        warnings.append(
            f"{transfer.upper()} is normally paired with Rec.2020 primaries; "
            f"got {spec.source.primaries}"
        )
    if spec.working.name == "linear-rec709" and transfer in ("pq", "hlg"):
        warnings.append(
            "HDR input is being mapped into a linear Rec.709 working space; "
            "wide-gamut highlights may clip"
        )
    if spec.display.tone_map.operator == "clip" and transfer in ("pq", "hlg", "slog3", "logc3"):
        warnings.append(
            f"clip tone mapping on {transfer} input discards highlight headroom; "
            "choose reinhard, filmic or hable for highlight roll-off"
        )
    if transfer in ("pq", "hlg") and spec.display.reference_white_nits <= 100.0:
        warnings.append(
            "reference_white_nits is low for HDR content; highlights will compress early"
        )
    return warnings


def clipping_report(
    stats: dict[str, JsonValue], spec: ColorTransformSpec | dict
) -> dict[str, JsonValue]:
    """Build explicit loss/clipping warnings from pipeline grid statistics."""
    spec = ColorTransformSpec.model_validate(spec)
    total = int(stats.get("grid_points", 0)) or 1
    warnings: list[str] = []
    gamut = int(stats.get("gamut_clipped_points", 0))
    if gamut:
        warnings.append(
            f"gamut clipping: {gamut}/{total} LUT grid points "
            f"({100.0 * gamut / total:.2f}%) fell outside the SDR "
            f"{spec.display.primaries} display gamut and were clipped"
        )
    highlights = int(stats.get("highlight_clipped_points", 0))
    if highlights:
        warnings.append(
            f"highlight clipping: {highlights}/{total} LUT grid points "
            f"({100.0 * highlights / total:.2f}%) exceeded SDR white and were clipped"
        )
    dark = int(stats.get("dark_input_points", 0))
    if dark:
        warnings.append(
            f"dark input clamping: {dark}/{total} LUT grid points "
            "decoded below linear black and were clamped to zero"
        )
    result = dict(stats)
    result["warnings"] = warnings
    result["gamut_clipped"] = bool(gamut)
    result["highlight_clipped"] = bool(highlights)
    result["display_primaries"] = spec.display.primaries
    result["source_primaries"] = spec.source.primaries
    return result


def analyze_transform(spec: ColorTransformSpec, size: int = 17) -> dict[str, JsonValue]:
    """Evaluate a LUT grid and return clipping/loss diagnostics without writing files."""
    spec = ColorTransformSpec.model_validate(spec)
    inputs, _ = _grid(size)
    _, stats = _evaluate_pipeline(spec, inputs, count_stats=True)
    report = clipping_report(stats, spec)
    report["spec_digest"] = spec_digest(spec, size)
    report["size"] = size
    report["warnings"] = [*spec_warnings(spec), *report["warnings"]]
    report["limitations"] = list(LIMITATIONS)
    return report


def _canonical_json(data) -> str:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def spec_digest(spec: ColorTransformSpec | dict, size: int = 17) -> str:
    """Stable digest covering engine, spec version, parameters and LUT size."""
    spec = ColorTransformSpec.model_validate(spec)
    if isinstance(size, bool) or not isinstance(size, int) or not 2 <= size <= 65:
        raise ValueError("LUT_3D_SIZE must be an integer between 2 and 65")
    payload = {
        "engine": COLOR_ENGINE,
        "version": spec.version,
        "spec": spec.model_dump(mode="json"),
        "size": size,
    }
    return hashlib.sha256(_canonical_json(payload).encode()).hexdigest()


def build_cube_text(
    spec: ColorTransformSpec,
    size: int = 17,
    *,
    title: str | None = None,
) -> tuple[str, dict[str, JsonValue]]:
    """Generate a legal deterministic .cube text and its clipping report.

    Grid values are ordered with red varying fastest, matching the .cube
    specification and Pillow's Color3DLUT table layout used by composite.py.
    """
    spec = ColorTransformSpec.model_validate(spec)
    inputs, _ = _grid(size)
    output, stats = _evaluate_pipeline(spec, inputs, count_stats=True)
    report = clipping_report(stats, spec)
    report["warnings"] = [*spec_warnings(spec), *report["warnings"]]
    report["limitations"] = list(LIMITATIONS)
    report["spec_digest"] = spec_digest(spec, size)
    report["size"] = size
    heading = title or f"OpenScissors managed color {COLOR_ENGINE}"
    heading = heading.replace('"', "'")
    lines = [
        f'TITLE "{heading}"',
        f"# format: {CUBE_FORMAT}",
        f"# engine: {COLOR_ENGINE}",
        f"# spec-digest: {report['spec_digest']}",
        (
            "# source-transfer: "
            f"{spec.source.transfer}; source-primaries: {spec.source.primaries}; "
            f"working: {spec.working.name}; display: {spec.display.transfer}"
        ),
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0 0 0",
        "DOMAIN_MAX 1 1 1",
    ]
    for red, green, blue in output:
        lines.append(
            f"{max(0.0, min(1.0, float(red))):.6f} "
            f"{max(0.0, min(1.0, float(green))):.6f} "
            f"{max(0.0, min(1.0, float(blue))):.6f}"
        )
    return "\n".join(lines) + "\n", report


def generate_cube(
    spec: ColorTransformSpec, size: int = 17, *, title: str | None = None
) -> str:
    """Return deterministic legal .cube text for a transform specification."""
    text, _ = build_cube_text(spec, size, title=title)
    return text


def parse_cube_text(text: str) -> dict[str, JsonValue]:
    """Parse and validate the normalized RGB .cube subset accepted by the compositor."""
    size = 0
    domain_min = (0.0, 0.0, 0.0)
    domain_max = (1.0, 1.0, 1.0)
    values: list[float] = []
    title = ""
    for line in text.splitlines():
        fields = line.split("#")[0].split()
        if not fields:
            continue
        if fields[0] == "TITLE":
            title = " ".join(fields[1:]).strip('"')
            continue
        if fields[0] == "LUT_3D_SIZE":
            if len(fields) != 2:
                raise ValueError("Invalid LUT_3D_SIZE line")
            size = int(fields[1])
            continue
        if fields[0] in ("DOMAIN_MIN", "DOMAIN_MAX"):
            if len(fields) != 4:
                raise ValueError(f"Invalid {fields[0]} line")
            triple = tuple(float(item) for item in fields[1:])
            if fields[0] == "DOMAIN_MIN":
                domain_min = triple
            else:
                domain_max = triple
            continue
        try:
            values.extend(float(item) for item in fields)
        except ValueError as exc:
            raise ValueError(f"Invalid cube numeric row: {line}") from exc
    if not 2 <= size <= 65:
        raise ValueError("Expected LUT_3D_SIZE between 2 and 65")
    if domain_min != (0.0, 0.0, 0.0) or domain_max != (1.0, 1.0, 1.0):
        raise ValueError("Only normalized [0,1] cube domains are supported")
    if len(values) != size**3 * 3:
        raise ValueError(
            f"Expected {size**3 * 3} cube values, found {len(values)}"
        )
    array = np.asarray(values, dtype=np.float64)
    if not np.all(np.isfinite(array)):
        raise ValueError("Cube values must be finite")
    if float(array.min()) < 0.0 or float(array.max()) > 1.0:
        raise ValueError("Cube values must lie inside [0, 1]")
    return {
        "format": CUBE_FORMAT,
        "title": title,
        "size": size,
        "domain_min": list(domain_min),
        "domain_max": list(domain_max),
        "entries": len(values) // 3,
        "values": values,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "min_value": float(array.min()),
        "max_value": float(array.max()),
    }


def resolve_under_root(root: Path | str, relative: str | Path) -> Path:
    """Resolve a project-relative path and reject traversal or symlink escape."""
    root_path = Path(root).resolve()
    raw = str(relative)
    if not raw or "\x00" in raw or "\\" in raw:
        raise ValueError("Invalid project-relative path")
    candidate_path = Path(raw)
    if candidate_path.is_absolute():
        raise ValueError("Expected a project-relative path")
    if any(part in ("..", "") for part in candidate_path.parts):
        raise ValueError("Path traversal outside the project is not allowed")
    candidate = (root_path / candidate_path).resolve()
    if not candidate.is_relative_to(root_path):
        raise ValueError("Path escapes the project directory")
    return candidate


def default_lut_relative(spec: ColorTransformSpec, size: int = 17) -> str:
    digest = spec_digest(spec, size)
    return f".osc/color/luts/{digest[:32]}.cube"


def _write_atomic(path: Path, data: bytes, *, overwrite: bool) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file():
            raise IsADirectoryError(str(path))
        if path.read_bytes() == data:
            return True
        if not overwrite:
            raise FileExistsError(f"Output already exists: {path}")
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return False


def write_lut(
    spec: ColorTransformSpec,
    root: Path | str,
    *,
    size: int = 17,
    relative: str | Path | None = None,
    overwrite: bool = False,
    title: str | None = None,
) -> dict[str, JsonValue]:
    """Write (or reuse) a deterministic cube and sidecar metadata under root.

    The default path is ``.osc/color/luts/<spec-digest>.cube``. Reuse validates
    exact content bytes; a different existing file requires ``overwrite=True``.
    """
    spec = ColorTransformSpec.model_validate(spec)
    root_path = Path(root).resolve()
    digest = spec_digest(spec, size)
    if relative is None:
        relative_path = default_lut_relative(spec, size)
    else:
        relative_path = Path(relative).as_posix()
        if Path(relative_path).suffix.lower() != ".cube":
            raise ValueError("Managed color LUT paths must end with .cube")
    target = resolve_under_root(root_path, relative_path)
    text, report = build_cube_text(spec, size, title=title)
    cube_sha = hashlib.sha256(text.encode()).hexdigest()
    reused = _write_atomic(target, text.encode("utf8"), overwrite=overwrite)
    metadata = {
        "format": MANIFEST_FORMAT,
        "engine": COLOR_ENGINE,
        "version": spec.version,
        "spec": spec.model_dump(mode="json"),
        "spec_digest": digest,
        "size": size,
        "relative_path": relative_path,
        "cube_sha256": cube_sha,
        "warnings": report["warnings"],
        "clipping": {
            key: value
            for key, value in report.items()
            if key not in ("warnings", "limitations")
        },
        "limitations": list(LIMITATIONS),
    }
    sidecar = target.with_name(target.name + ".json")
    sidecar_bytes = (
        json.dumps(metadata, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf8")
    if not sidecar.exists() or sidecar.read_bytes() != sidecar_bytes:
        _write_atomic(sidecar, sidecar_bytes, overwrite=True)
    return {
        "format": CUBE_FORMAT,
        "engine": COLOR_ENGINE,
        "relative_path": relative_path,
        "path": str(target),
        "size": size,
        "spec_digest": digest,
        "sha256": cube_sha,
        "reused": reused,
        "warnings": report["warnings"],
        "clipping": metadata["clipping"],
        "limitations": list(LIMITATIONS),
    }


def preset_transform(name: str, **overrides) -> ColorTransformSpec:
    """Build a documented preset transform for a common SDR or log/HDR source."""
    presets = {
        "srgb": ColorTransformSpec(
            name="srgb",
            source=ColorSpaceSpec(transfer="srgb", primaries="rec709"),
            working=WorkingSpace(name="linear-rec709"),
            display=DisplayTransform(
                transfer="srgb", tone_map=ToneMap(operator="clip")
            ),
        ),
        "rec709": ColorTransformSpec(
            name="rec709",
            source=ColorSpaceSpec(transfer="rec709", primaries="rec709"),
            working=WorkingSpace(name="linear-rec709"),
            display=DisplayTransform(
                transfer="rec709", tone_map=ToneMap(operator="clip")
            ),
        ),
        "slog3": ColorTransformSpec(
            name="slog3",
            source=ColorSpaceSpec(transfer="slog3", primaries="sgamut3cine"),
            working=WorkingSpace(name="linear-rec709"),
            display=DisplayTransform(
                transfer="srgb", tone_map=ToneMap(operator="filmic")
            ),
        ),
        "logc3": ColorTransformSpec(
            name="logc3",
            source=ColorSpaceSpec(transfer="logc3", primaries="arriwide3"),
            working=WorkingSpace(name="linear-rec709"),
            display=DisplayTransform(
                transfer="srgb", tone_map=ToneMap(operator="filmic")
            ),
        ),
        "pq": ColorTransformSpec(
            name="pq",
            source=ColorSpaceSpec(transfer="pq", primaries="rec2020"),
            working=WorkingSpace(name="linear-rec2020"),
            display=DisplayTransform(
                transfer="srgb", tone_map=ToneMap(operator="reinhard")
            ),
        ),
        "hlg": ColorTransformSpec(
            name="hlg",
            source=ColorSpaceSpec(transfer="hlg", primaries="rec2020"),
            working=WorkingSpace(name="linear-rec2020"),
            display=DisplayTransform(
                transfer="srgb", tone_map=ToneMap(operator="reinhard")
            ),
        ),
    }
    if name not in presets:
        raise ValueError(
            "Unknown color preset; choose one of: " + ", ".join(sorted(presets))
        )
    if not overrides:
        return presets[name]
    data = {**presets[name].model_dump(mode="python"), **overrides}
    return ColorTransformSpec.model_validate(data)


def _clip_lookup(project: Project, sequence: str, clip_id: str):
    seq = project.sequence(sequence)
    matches = []
    for track in seq.tracks:
        for clip in track.clips:
            if clip.id == clip_id:
                matches.append((track, clip))
    if not matches:
        raise ValueError(f"Unknown clip: {clip_id}")
    if len(matches) > 1:
        raise ValueError(f"Clip ID is ambiguous across tracks: {clip_id}")
    return matches[0]


def _clip_is_neutral(grade: Grade) -> bool:
    current = grade.model_dump(mode="python", exclude={"lut"})
    default = Grade().model_dump(mode="python", exclude={"lut"})
    return current == default


def build_clip_operations(
    project: Project,
    root: Path | str,
    assignments,
    *,
    sequence: str = "main",
    lut_size: int = 17,
) -> tuple[list[Visual], dict]:
    """Validate assignments, write deterministic LUTs and build ordinary Visual ops.

    The supplied Project is never modified. Applying the returned operations in
    one batch is atomic through the shared edit engine.
    """
    root_path = Path(root).resolve()
    project.sequence(sequence)
    seen_clips: set[str] = set()
    plans: list[dict] = []
    for item in assignments:
        assignment = (
            item
            if isinstance(item, ClipAssignment)
            else ClipAssignment.model_validate(item)
        )
        if assignment.clip_id in seen_clips:
            raise ValueError(f"Duplicate assignment for clip: {assignment.clip_id}")
        seen_clips.add(assignment.clip_id)
        track, clip = _clip_lookup(project, sequence, assignment.clip_id)
        if assignment.track is not None and assignment.track != track.id:
            raise ValueError(
                f"Clip {clip.id} is on track {track.id}, not {assignment.track}"
            )
        size = lut_size if assignment.lut_size is None else assignment.lut_size
        spec = ColorTransformSpec.model_validate(assignment.transform)
        target_relative = default_lut_relative(spec, size)
        existing = clip.picture.grade.lut
        if existing is not None and existing != target_relative:
            if not assignment.overwrite_lut:
                raise ValueError(
                    f"Clip {clip.id} already has grade.lut={existing}; "
                    "pass overwrite_lut=True to replace it"
                )
        plans.append(
            {
                "assignment": assignment,
                "track": track,
                "clip": clip,
                "size": size,
                "spec": spec,
                "target_relative": target_relative,
                "existing_lut": existing,
            }
        )
    artifacts: dict[tuple[str, int], dict] = {}
    overwrite_flags: dict[tuple[str, int], bool] = {}
    for plan in plans:
        key = (spec_digest(plan["spec"], plan["size"]), plan["size"])
        overwrite_flags[key] = overwrite_flags.get(key, False) or bool(
            plan["assignment"].overwrite_lut
        )
    operations: list[Visual] = []
    reports: list[dict] = []
    for plan in plans:
        spec = plan["spec"]
        size = plan["size"]
        clip = plan["clip"]
        track = plan["track"]
        key = (spec_digest(spec, size), size)
        if key not in artifacts:
            artifacts[key] = write_lut(
                spec,
                root_path,
                size=size,
                overwrite=overwrite_flags.get(key, False),
            )
        artifact = artifacts[key]
        grade = clip.picture.grade
        warnings = list(
            dict.fromkeys(
                [*spec_warnings(spec), *artifact.get("warnings", [])]
            )
        )
        if not _clip_is_neutral(grade):
            warnings.append(
                f"clip {clip.id} has existing non-neutral grade settings that "
                "composite applies before the managed LUT"
            )
        if plan["existing_lut"] is not None:
            if plan["existing_lut"] == artifact["relative_path"]:
                warnings.append(
                    f"clip {clip.id} already referenced this managed LUT; "
                    "operation is idempotent"
                )
            else:
                warnings.append(
                    f"clip {clip.id} replaced existing lut {plan['existing_lut']}"
                )
        grade_doc = grade.model_dump(mode="python")
        grade_doc["lut"] = artifact["relative_path"]
        new_grade = Grade.model_validate(grade_doc)
        picture_doc = clip.picture.model_dump(mode="python")
        picture_doc["grade"] = new_grade.model_dump(mode="python")
        new_picture = Picture.model_validate(picture_doc)
        operations.append(
            Visual(
                sequence=sequence,
                track=track.id,
                clip_id=clip.id,
                settings=new_picture,
            )
        )
        reports.append(
            {
                "clip_id": clip.id,
                "track": track.id,
                "sequence": sequence,
                "asset": clip.asset,
                "lut": artifact["relative_path"],
                "spec_digest": artifact["spec_digest"],
                "spec": spec.model_dump(mode="json"),
                "lut_size": size,
                "artifact": artifact,
                "spec_warnings": spec_warnings(spec),
                "warnings": warnings,
                "previous_lut": plan["existing_lut"],
                "limitations": list(LIMITATIONS),
            }
        )
    report = {
        "format": APPLY_FORMAT,
        "engine": COLOR_ENGINE,
        "sequence": sequence,
        "revision": project.revision,
        "previous_revision": project.revision,
        "changed": bool(operations),
        "clips": reports,
        "operations": [op.model_dump(mode="json") for op in operations],
        "warnings": [warning for item in reports for warning in item["warnings"]],
        "limitations": list(LIMITATIONS),
    }
    return operations, report


def apply_clip_transforms(
    project: Project,
    root: Path | str,
    assignments,
    *,
    sequence: str = "main",
    lut_size: int = 17,
) -> tuple[Project, dict]:
    """Apply per-clip managed color through one atomic Visual batch."""
    operations, report = build_clip_operations(
        project, root, assignments, sequence=sequence, lut_size=lut_size
    )
    if not operations:
        return project, report
    updated = apply_edit(project, *operations, root=root)
    report["revision"] = updated.revision
    report["changed"] = updated != project
    report["clips"] = report["clips"]
    return updated, report


def apply_store_transforms(store, assignments, *, expected: int | None = None, **kwargs):
    """Apply clip transforms to a Store snapshot with optimistic concurrency."""
    project = store.load()
    operations, report = build_clip_operations(
        project,
        store.path.parent,
        assignments,
        **kwargs,
    )
    if not operations:
        return project, report
    updated = store.commit(
        *operations, expected=project.revision if expected is None else expected
    )
    report["revision"] = updated.revision
    report["changed"] = updated != project
    return updated, report


_COLOR_TAG_MAP: dict[str, str] = {
    "bt709": "rec709",
    "bt2020nc": "rec2020",
    "bt2020c": "rec2020",
}

_TRANSFER_TAG_MAP: dict[str, str] = {
    "bt709": "rec709",
    "iec61966-2-1": "srgb",
    "linear": "linear",
    "gamma22": "gamma22",
    "gamma24": "gamma24",
    "smpte2084": "pq",
    "arib-std-b67": "hlg",
}

_KNOWN_UNSUPPORTED_TAGS = {
    "bt470m",
    "bt470bg",
    "smpte170m",
    "smpte240m",
    "film",
    "smpte428",
    "log100",
    "log316",
    "bt2020-10",
    "bt2020-12",
    "smpte432",
    "ictcp",
}


def _classify_tags(color: str | None, transfer: str | None) -> dict:
    color_key = (color or "").strip().lower() or None
    transfer_key = (transfer or "").strip().lower() or None
    warnings: list[str] = []
    unsupported: list[str] = []
    primaries = None if color_key is None else _COLOR_TAG_MAP.get(color_key)
    trc = None if transfer_key is None else _TRANSFER_TAG_MAP.get(transfer_key)
    if color_key is not None and primaries is None:
        unsupported.append(f"color_space={color_key}")
        warnings.append(
            f"media color_space tag {color_key} is not supported by the "
            "managed color primaries tables"
        )
    if transfer_key is not None and trc is None:
        unsupported.append(f"color_transfer={transfer_key}")
        warnings.append(
            f"media color_transfer tag {transfer_key} is not supported by the "
            "managed color transfer functions"
        )
    if color_key is None and transfer_key is None:
        warnings.append(
            "source color and transfer metadata are missing; no transform "
            "was inferred or applied"
        )
    if primaries is not None and trc is not None:
        source = ColorSpaceSpec(transfer=trc, primaries=primaries)
        if (trc, primaries) == ("srgb", "rec709"):
            preset = "srgb"
        elif (trc, primaries) == ("rec709", "rec709"):
            preset = "rec709"
        elif (trc, primaries) == ("pq", "rec2020"):
            preset = "pq"
        elif (trc, primaries) == ("hlg", "rec2020"):
            preset = "hlg"
        else:
            preset = None
        if preset is not None:
            suggested = preset_transform(preset)
        else:
            working = (
                WorkingSpace(name="linear-rec2020")
                if primaries == "rec2020" and trc in ("pq", "hlg")
                else WorkingSpace(name="linear-rec709")
            )
            display = DisplayTransform(
                transfer="srgb",
                tone_map=ToneMap(
                    operator="reinhard" if trc in ("pq", "hlg") else "clip"
                ),
            )
            suggested = ColorTransformSpec(
                name="inferred",
                source=source,
                working=working,
                display=display,
            )
        warnings.extend(spec_warnings(suggested))
        return {
            "color_tag": color_key,
            "transfer_tag": transfer_key,
            "primaries": primaries,
            "transfer": trc,
            "supported": True,
            "inferred_preset": preset,
            "suggested_spec": suggested.model_dump(mode="json"),
            "warnings": warnings,
            "unsupported": unsupported,
            "automatic_transform": False,
        }
    return {
        "color_tag": color_key,
        "transfer_tag": transfer_key,
        "primaries": primaries,
        "transfer": trc,
        "supported": False,
        "inferred_preset": None,
        "suggested_spec": None,
        "warnings": warnings,
        "unsupported": unsupported,
        "automatic_transform": False,
    }


def classify_media_info(info: MediaInfo | dict) -> dict:
    """Inspect MediaInfo color/transfer tags without modifying or applying anything."""
    parsed = info if isinstance(info, MediaInfo) else MediaInfo.model_validate(info)
    result = _classify_tags(parsed.color, parsed.transfer)
    result["width"] = parsed.width
    result["height"] = parsed.height
    result["fps"] = None if parsed.fps is None else str(parsed.fps)
    result["fingerprint"] = parsed.fingerprint
    return result


def inspect_media_metadata(project: Project) -> list[dict]:
    """Classify every asset's stored MediaInfo tags in deterministic ID order."""
    return [
        {
            "id": asset.id,
            "kind": asset.kind,
            "path": asset.path,
            "metadata": {
                "color": asset.info.color,
                "transfer": asset.info.transfer,
                "layout": asset.info.layout,
                "width": asset.info.width,
                "height": asset.info.height,
                "fps": None
                if asset.info.fps is None
                else str(asset.info.fps),
                "fingerprint": asset.info.fingerprint,
            },
            "classification": classify_media_info(asset.info),
        }
        for asset in sorted(project.assets, key=lambda item: item.id)
    ]


def read_lut_metadata(root: Path | str, relative: str | Path) -> dict | None:
    """Read managed sidecar metadata for a cube path, or None if not managed."""
    root_path = Path(root).resolve()
    maybe = Path(str(relative))
    candidates = []
    if maybe.is_absolute():
        try:
            rel = maybe.resolve().relative_to(root_path)
        except ValueError:
            raise ValueError("LUT path escapes the project directory") from None
        candidates.append(rel.as_posix())
    else:
        candidates.append(maybe.as_posix())
    sidecars = []
    for rel in candidates:
        cube = resolve_under_root(root_path, rel)
        sidecars.append(cube.with_name(cube.name + ".json"))
    for sidecar in sidecars:
        if not sidecar.is_file():
            continue
        try:
            data = json.loads(sidecar.read_text(encoding="utf8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("format") == MANIFEST_FORMAT:
            return data
    return None


def _clip_entries(project: Project, root_path: Path, sequence: str) -> list[dict]:
    seq = project.sequence(sequence)
    entries = []
    for track in seq.tracks:
        for clip in track.clips:
            lut = clip.picture.grade.lut
            item: dict = {
                "sequence": seq.id,
                "track": track.id,
                "clip_id": clip.id,
                "asset": clip.asset,
                "lut": lut,
                "managed": False,
                "metadata_valid": None,
                "spec": None,
                "spec_digest": None,
                "lut_size": None,
                "warnings": [],
                "problems": [],
            }
            if lut is not None:
                try:
                    path = resolve_under_root(root_path, lut)
                except ValueError as exc:
                    item["problems"].append(f"unsafe grade.lut path: {exc}")
                else:
                    if not path.is_file():
                        item["problems"].append(
                            f"grade.lut file does not exist: {lut}"
                        )
                    metadata = read_lut_metadata(root_path, lut)
                    if metadata is not None:
                        item["managed"] = True
                        item["spec"] = metadata.get("spec")
                        item["spec_digest"] = metadata.get("spec_digest")
                        item["lut_size"] = metadata.get("size")
                        item["warnings"].extend(metadata.get("warnings", []))
                        problems = []
                        if metadata.get("engine") != COLOR_ENGINE:
                            problems.append("sidecar engine mismatch")
                        if path.is_file():
                            actual = hashlib.sha256(path.read_bytes()).hexdigest()
                            if actual != metadata.get("cube_sha256"):
                                problems.append("cube sha256 does not match sidecar")
                        try:
                            spec = ColorTransformSpec.model_validate(
                                metadata.get("spec")
                            )
                            size = int(metadata.get("size"))
                            expected = spec_digest(spec, size)
                            if expected != metadata.get("spec_digest"):
                                problems.append("spec digest mismatch")
                        except (ValueError, TypeError):
                            problems.append("sidecar spec is invalid")
                        item["metadata_valid"] = not problems
                        item["problems"].extend(problems)
                    else:
                        item["warnings"].append(
                            f"unmanaged grade.lut on clip {clip.id}: {lut}"
                        )
            entries.append(item)
    return entries


def color_manifest(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    verify_files: bool = False,
) -> dict:
    """Return versioned project/session manifest metadata for managed color."""
    root_path = Path(root).resolve()
    assets = inspect_media_metadata(project)
    clips = _clip_entries(project, root_path, sequence)
    warnings = [
        warning
        for asset in assets
        for warning in asset["classification"]["warnings"]
    ] + [warning for clip in clips for warning in clip["warnings"]]
    problems = [problem for clip in clips for problem in clip["problems"]]
    result = {
        "format": MANIFEST_FORMAT,
        "engine": COLOR_ENGINE,
        "revision": project.revision,
        "sequence": sequence,
        "policy": "explicit-only",
        "automatic_transform": False,
        "working_spaces": list(WORKING_SPACES),
        "input_presets": ["srgb", "rec709", "slog3", "logc3", "pq", "hlg"],
        "transfers": list(TRANSFERS),
        "primaries": list(PRIMARIES),
        "assets": assets,
        "clips": clips,
        "transformed": any(clip["managed"] for clip in clips),
        "warnings": warnings,
        "problems": problems,
        "limitations": list(LIMITATIONS),
    }
    if verify_files:
        result["verification"] = verify_managed_project(
            project, root_path, sequence=sequence
        )
    return result


def session_color_metadata(
    project: Project, root: Path | str, *, sequence: str = "main"
) -> dict:
    """Compact managed-color metadata suitable for live/session manifests."""
    return color_manifest(project, root, sequence=sequence, verify_files=False)


def inspect_color(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    verify_files: bool = False,
) -> dict:
    """Diagnostics for source metadata and per-clip managed transforms."""
    manifest = color_manifest(
        project, root, sequence=sequence, verify_files=verify_files
    )
    return {
        "format": INSPECT_FORMAT,
        "engine": COLOR_ENGINE,
        "revision": manifest["revision"],
        "sequence": sequence,
        "policy": manifest["policy"],
        "automatic_transform": False,
        "working_spaces": manifest["working_spaces"],
        "input_presets": manifest["input_presets"],
        "assets": manifest["assets"],
        "clips": manifest["clips"],
        "transformed": manifest["transformed"],
        "warnings": manifest["warnings"],
        "problems": manifest["problems"],
        "limitations": manifest["limitations"],
    }


def verify_lut_artifact(
    root: Path | str,
    relative: str | Path,
    *,
    spec: ColorTransformSpec | dict | None = None,
    size: int | None = None,
    tolerance: float = 1e-5,
) -> dict:
    """Check a cube file for legal syntax and, when known, exact deterministic match."""
    root_path = Path(root).resolve()
    result: dict = {
        "format": CUBE_FORMAT,
        "relative_path": None,
        "ok": False,
        "problems": [],
        "warnings": [],
        "size": None,
        "entries": None,
        "sha256": None,
        "expected_sha256": None,
        "max_abs_error": None,
        "sidecar": None,
    }
    try:
        target = resolve_under_root(root_path, relative)
        result["relative_path"] = target.relative_to(root_path).as_posix()
    except ValueError as exc:
        result["problems"].append(f"unsafe LUT path: {exc}")
        return result
    if not target.is_file():
        result["problems"].append("LUT file does not exist")
        return result
    text = target.read_text(encoding="utf8")
    try:
        parsed = parse_cube_text(text)
    except ValueError as exc:
        result["problems"].append(f"invalid cube: {exc}")
        return result
    actual_sha = hashlib.sha256(text.encode("utf8")).hexdigest()
    result.update(
        size=parsed["size"],
        entries=parsed["entries"],
        sha256=actual_sha,
        min_value=parsed["min_value"],
        max_value=parsed["max_value"],
    )
    sidecar = target.with_name(target.name + ".json")
    sidecar_data = None
    if sidecar.is_file():
        try:
            sidecar_data = json.loads(sidecar.read_text(encoding="utf8"))
        except (OSError, ValueError) as exc:
            result["problems"].append(f"invalid sidecar JSON: {exc}")
        else:
            result["sidecar"] = sidecar_data
            if sidecar_data.get("format") != MANIFEST_FORMAT:
                result["problems"].append("sidecar format mismatch")
            if sidecar_data.get("engine") != COLOR_ENGINE:
                result["problems"].append("sidecar engine mismatch")
            if sidecar_data.get("cube_sha256") != actual_sha:
                result["warnings"].append("sidecar cube_sha256 does not match file")
    if isinstance(spec, dict):
        spec = ColorTransformSpec.model_validate(spec)
    if spec is None and isinstance(sidecar_data, dict):
        try:
            spec = ColorTransformSpec.model_validate(sidecar_data.get("spec"))
            if size is None:
                size = int(sidecar_data.get("size"))
        except (ValueError, TypeError):
            result["problems"].append("sidecar spec is invalid")
            return result
    if spec is not None:
        size = 17 if size is None else size
        try:
            expected_text, _ = build_cube_text(spec, size)
            expected = parse_cube_text(expected_text)
        except ValueError as exc:
            result["problems"].append(f"cannot rebuild expected cube: {exc}")
            return result
        expected_sha = expected["sha256"]
        result["expected_sha256"] = expected_sha
        if size != parsed["size"]:
            result["problems"].append(
                f"cube size {parsed['size']} does not match expected {size}"
            )
        actual_values = np.asarray(parsed["values"], dtype=np.float64)
        expected_values = np.asarray(expected["values"], dtype=np.float64)
        if len(actual_values) == len(expected_values):
            error = float(np.max(np.abs(actual_values - expected_values)))
            result["max_abs_error"] = error
            if error > tolerance:
                result["problems"].append(
                    f"cube values differ from expected by {error:.6g}"
                )
        if actual_sha != expected_sha:
            result["problems"].append("cube sha256 does not match expected content")
        if isinstance(sidecar_data, dict):
            expected_digest = spec_digest(spec, size)
            if sidecar_data.get("spec_digest") != expected_digest:
                result["problems"].append("sidecar spec_digest mismatch")
    result["ok"] = not result["problems"]
    return result


def verify_managed_project(
    project: Project, root: Path | str, *, sequence: str = "main"
) -> dict:
    """Verify every managed clip LUT: safe path, sidecar and deterministic content."""
    root_path = Path(root).resolve()
    clips = []
    problems: list[str] = []
    warnings: list[str] = []
    artifacts: dict[str, dict] = {}
    for track in project.sequence(sequence).tracks:
        for clip in track.clips:
            lut = clip.picture.grade.lut
            if lut is None:
                continue
            item = {
                "track": track.id,
                "clip_id": clip.id,
                "lut": lut,
                "managed": False,
                "ok": True,
                "problems": [],
                "warnings": [],
            }
            metadata = None
            try:
                metadata = read_lut_metadata(root_path, lut)
            except ValueError as exc:
                item["problems"].append(f"unsafe grade.lut path: {exc}")
            if metadata is None:
                item["warnings"].append("unmanaged grade.lut; not verified as managed")
            else:
                item["managed"] = True
                key = resolve_under_root(root_path, lut).relative_to(root_path).as_posix()
                if key not in artifacts:
                    artifacts[key] = verify_lut_artifact(
                        root_path,
                        key,
                        spec=metadata.get("spec"),
                        size=int(metadata.get("size") or 17),
                    )
                verification = artifacts[key]
                item["verification"] = verification
                item["problems"].extend(verification["problems"])
                item["warnings"].extend(verification["warnings"])
                item["ok"] = verification["ok"]
            if item["problems"]:
                problems.extend(
                    f"{item['clip_id']}: {problem}" for problem in item["problems"]
                )
            if item["warnings"]:
                warnings.extend(
                    f"{item['clip_id']}: {warning}" for warning in item["warnings"]
                )
            clips.append(item)
    return {
        "format": INSPECT_FORMAT,
        "engine": COLOR_ENGINE,
        "revision": project.revision,
        "sequence": sequence,
        "ok": not problems,
        "clips": clips,
        "artifacts": artifacts,
        "warnings": warnings,
        "problems": problems,
        "limitations": list(LIMITATIONS),
    }


def _image_array(value, label: str) -> np.ndarray:
    if isinstance(value, np.ndarray):
        array = value
    else:
        from PIL import Image

        if isinstance(value, Image.Image):
            array = np.asarray(value.convert("RGB"))
        else:
            array = np.asarray(value)
    if array.ndim != 3 or array.shape[-1] != 3:
        raise ValueError(f"{label} must be an HxWx3 RGB image or uint8 array")
    if array.dtype != np.uint8:
        if not np.all(np.isfinite(array)) or array.min() < 0 or array.max() > 255:
            raise ValueError(f"{label} must contain 0-255 integer levels")
        array = np.clip(np.rint(array), 0, 255).astype(np.uint8)
    return array


def verify_transform_render(
    source_rgb,
    rendered_rgb,
    spec: ColorTransformSpec | dict,
    *,
    tolerance: float = 12.0,
) -> dict:
    """Compare a rendered graded image with the documented transform of a source image.

    The renderer applies a trilinearly interpolated 3D LUT; this check compares
    against the exact float transform with an explicit tolerance for LUT
    interpolation and 8-bit output quantization. The default covers 17³ LUTs
    on steep log curves near black; stricter callers can pass a smaller
    tolerance, larger LUT sizes or linear/HDR fixtures.
    """
    spec = ColorTransformSpec.model_validate(spec)
    source = _image_array(source_rgb, "source_rgb")
    rendered = _image_array(rendered_rgb, "rendered_rgb")
    if source.shape != rendered.shape:
        raise ValueError("source_rgb and rendered_rgb must have identical shapes")
    expected = np.clip(
        np.rint(evaluate_transform(spec, source.astype(np.float64) / 255.0) * 255.0),
        0,
        255,
    )
    difference = np.abs(rendered.astype(np.float64) - expected)
    max_error = float(difference.max()) if difference.size else 0.0
    mean_error = float(difference.mean()) if difference.size else 0.0
    neutral_source = (source[:, :, 0] == source[:, :, 1]) & (
        source[:, :, 1] == source[:, :, 2]
    )
    neutral_preserved = True
    neutral_max_spread = 0.0
    if neutral_source.any():
        picked = rendered[neutral_source].astype(np.float64)
        spread = picked.max(axis=1) - picked.min(axis=1)
        neutral_max_spread = float(spread.max()) if spread.size else 0.0
        neutral_preserved = bool(neutral_max_spread <= tolerance)
    return {
        "format": APPLY_FORMAT,
        "engine": COLOR_ENGINE,
        "ok": max_error <= tolerance,
        "tolerance": tolerance,
        "max_abs_error": max_error,
        "mean_abs_error": mean_error,
        "samples": int(difference.size // 3),
        "shape": list(source.shape),
        "neutral_preserved": neutral_preserved,
        "neutral_max_spread": neutral_max_spread,
        "warnings": spec_warnings(spec),
        "limitations": list(LIMITATIONS),
    }


def verify_managed_render(
    source_rgb,
    rendered_rgb,
    spec: ColorTransformSpec | dict,
    *,
    tolerance: float = 12.0,
) -> dict:
    """Alias with an explicit managed-render name for integration surfaces."""
    return verify_transform_render(
        source_rgb, rendered_rgb, spec, tolerance=tolerance
    )
