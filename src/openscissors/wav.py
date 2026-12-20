"""Minimal RIFF/WAVE integer PCM reader including WAVE_FORMAT_EXTENSIBLE.

Python 3.11's stdlib ``wave`` module rejects the WAVE_FORMAT_EXTENSIBLE
headers FFmpeg writes for 24-bit PCM, so audio consumers share this reader.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

__all__ = ["PcmWav", "WavFormatError", "read_pcm_wav"]

_PCM_FORMAT = 0x0001
_EXTENSIBLE_FORMAT = 0xFFFE
_PCM_SUBFORMAT = bytes.fromhex("0100000000001000800000aa00389b71")


class WavFormatError(ValueError):
    """Raised when a WAV file is not supported integer PCM."""


@dataclass(frozen=True)
class PcmWav:
    channels: int
    sample_width: int
    sample_rate: int
    frames: int
    data: bytes


def _parse_fmt(chunk: bytes) -> tuple[int, int, int, int]:
    if len(chunk) < 16:
        raise WavFormatError("WAV fmt chunk is truncated")
    tag, channels, rate, _byte_rate, block_align, bits = struct.unpack_from(
        "<HHIIHH", chunk, 0
    )
    if tag == _EXTENSIBLE_FORMAT:
        if len(chunk) < 40:
            raise WavFormatError("WAVE_FORMAT_EXTENSIBLE fmt chunk is truncated")
        extension_size = struct.unpack_from("<H", chunk, 16)[0]
        if extension_size < 22 or chunk[24:40] != _PCM_SUBFORMAT:
            raise WavFormatError("Unsupported WAVE_FORMAT_EXTENSIBLE subtype")
        tag = _PCM_FORMAT
    if tag != _PCM_FORMAT:
        raise WavFormatError(f"Unsupported WAV format tag: {tag}")
    if channels <= 0 or rate <= 0 or bits <= 0 or bits % 8:
        raise WavFormatError("Invalid WAV format parameters")
    width = bits // 8
    if block_align and block_align != channels * width:
        raise WavFormatError("Unsupported WAV block alignment")
    return channels, width, rate, block_align or channels * width


def read_pcm_wav(path: str | Path) -> PcmWav:
    raw = Path(path).read_bytes()
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise WavFormatError("Not a RIFF/WAVE file")
    fmt = None
    data = None
    data_size = 0
    offset = 12
    while offset + 8 <= len(raw):
        chunk_id = raw[offset : offset + 4]
        size = struct.unpack_from("<I", raw, offset + 4)[0]
        start = offset + 8
        end = min(start + size, len(raw))
        if chunk_id == b"fmt " and fmt is None:
            fmt = raw[start:end]
        elif chunk_id == b"data" and data is None:
            data = raw[start:end]
            data_size = size
        offset = start + size + (size & 1)
    if fmt is None:
        raise WavFormatError("WAV file has no fmt chunk")
    if data is None:
        raise WavFormatError("WAV file has no data chunk")
    channels, width, rate, block_align = _parse_fmt(fmt)
    frames = data_size // block_align
    return PcmWav(
        channels=channels,
        sample_width=width,
        sample_rate=rate,
        frames=frames,
        data=data[: frames * block_align],
    )
