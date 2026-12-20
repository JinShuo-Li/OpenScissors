"""Minimal internal helpers shared across OpenScissors modules."""

from __future__ import annotations

import hashlib
import math
from fractions import Fraction
from pathlib import Path
from typing import NoReturn, TypeVar

_Num = TypeVar("_Num", int, float)

_SHA256_CHUNK_SIZE = 1024 * 1024


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_SHA256_CHUNK_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def reject_json_constant(value: str) -> NoReturn:
    """Raise ValueError when JSON input contains NaN, Infinity, or -Infinity."""
    raise ValueError(f"Non-finite JSON value is not allowed: {value}")


def clamp(value: _Num, low: _Num, high: _Num) -> _Num:
    """Clamp value into [low, high]; reject NaN instead of turning it into high."""
    if isinstance(value, float) and math.isnan(value):
        raise ValueError("Cannot clamp NaN value")
    return max(low, min(high, value))


def round_half_up(value: Fraction) -> int:
    """Round a rational value to the nearest integer, breaking ties toward +inf."""
    floor = value.numerator // value.denominator
    remainder = value - floor
    return floor + 1 if remainder >= Fraction(1, 2) else floor


def fresh_id(base: str, used: set[str], *, sep: str = "-") -> str:
    """Return a unique id derived from base and record it in used."""
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}{sep}{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate
