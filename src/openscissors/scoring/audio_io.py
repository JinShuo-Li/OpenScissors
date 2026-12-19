"""Deterministic audio encoding, decoding and checksums."""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
from pathlib import Path

import numpy as np

__all__ = [
    "AudioEncodingError",
    "decode_audio_bytes",
    "encode_audio",
    "ffmpeg_executable",
    "read_audio_file",
    "sha256_bytes",
    "sha256_file",
    "write_audio_file",
]

ByteAudio = np.ndarray


class AudioEncodingError(RuntimeError):
    """Raised when deterministic audio encoding/decoding is unavailable."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ffmpeg_executable() -> str | None:
    return shutil.which("ffmpeg")


def _as_stereo_float(audio: np.ndarray) -> np.ndarray:
    array = np.asarray(audio, dtype=np.float64)
    if array.ndim == 1:
        array = np.stack((array, array), axis=1)
    if array.ndim != 2 or array.shape[1] < 1:
        raise ValueError("Audio must be a 1-D or (frames, channels) array")
    if not np.all(np.isfinite(array)):
        raise ValueError("Audio contains non-finite samples")
    return array


def _encode_wav_pcm24(audio: np.ndarray, sample_rate: int) -> bytes:
    array = _as_stereo_float(audio)
    channels = array.shape[1]
    if sample_rate <= 0:
        raise ValueError("Sample rate must be positive")
    clipped = np.clip(array, -1.0, 1.0)
    # Deterministic symmetrical quantization, floor(1.5 + x) for positive,
    # ceil(-1.5 + x) for negative (round half away from zero).
    scaled = np.where(clipped >= 0, np.floor(clipped * 8388607.0 + 0.5),
                      np.ceil(clipped * 8388607.0 - 0.5)).astype(np.int32)
    scaled = np.clip(scaled, -8388608, 8388607)
    bytes_le = np.empty((scaled.shape[0], channels, 3), dtype=np.uint8)
    bytes_le[:, :, 0] = (scaled & 0xFF).astype(np.uint8)
    bytes_le[:, :, 1] = ((scaled >> 8) & 0xFF).astype(np.uint8)
    bytes_le[:, :, 2] = ((scaled >> 16) & 0xFF).astype(np.uint8)
    data = bytes_le.tobytes()
    block_align = channels * 3
    byte_rate = sample_rate * block_align
    header = bytearray()
    header += b"RIFF"
    header += struct.pack("<I", 36 + len(data))
    header += b"WAVE"
    header += b"fmt "
    header += struct.pack(
        "<IHHIIHH", 16, 1, channels, sample_rate, byte_rate, block_align, 24
    )
    header += b"data"
    header += struct.pack("<I", len(data))
    return bytes(header) + data


def _ffmpeg_binary() -> str:
    binary = ffmpeg_executable()
    if binary is None:
        raise AudioEncodingError(
            "FFmpeg executable not found; FLAC encoding/decoding is unavailable. "
            "Install FFmpeg or use WAV output."
        )
    return binary


def _encode_flac(audio: np.ndarray, sample_rate: int) -> bytes:
    array = _as_stereo_float(audio)
    channels = array.shape[1]
    binary = _ffmpeg_binary()
    raw = np.clip(array, -1.0, 1.0).astype("<f4").tobytes()
    command = [
        binary, "-hide_banner", "-loglevel", "error",
        "-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels),
        "-i", "pipe:0",
        "-c:a", "flac", "-compression_level", "5",
        "-fflags", "+bitexact", "-flags:a", "+bitexact",
        "-f", "flac", "pipe:1",
    ]
    result = subprocess.run(command, input=raw, capture_output=True, check=False)
    if result.returncode != 0:
        raise AudioEncodingError(
            "FFmpeg FLAC encoding failed: "
            + result.stderr.decode("utf-8", errors="replace").strip()
        )
    return result.stdout


def encode_audio(
    audio: np.ndarray,
    *,
    format: str = "wav",
    sample_rate: int = 48000,
) -> bytes:
    """Encode PCM24 WAV or deterministic FLAC bytes."""
    fmt = format.lower()
    if fmt == "wav":
        return _encode_wav_pcm24(audio, sample_rate)
    if fmt == "flac":
        return _encode_flac(audio, sample_rate)
    raise ValueError(f"Unsupported audio format: {format}")


def decode_audio_bytes(
    data: bytes,
    *,
    sample_rate: int = 48000,
    channels: int = 2,
) -> np.ndarray:
    """Decode WAV/FLAC bytes to float stereo at ``sample_rate`` with FFmpeg."""
    binary = _ffmpeg_binary()
    command = [
        binary, "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-vn", "-f", "f32le", "-ac", str(channels), "-ar", str(sample_rate),
        "pipe:1",
    ]
    result = subprocess.run(command, input=data, capture_output=True, check=False)
    if result.returncode != 0:
        raise AudioEncodingError(
            "FFmpeg audio decoding failed: "
            + result.stderr.decode("utf-8", errors="replace").strip()
        )
    array = np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)
    if array.size % channels:
        raise AudioEncodingError("Decoded audio has an incomplete frame")
    return array.reshape(-1, channels)


def read_audio_file(
    path: str | Path,
    *,
    sample_rate: int = 48000,
    channels: int = 2,
) -> np.ndarray:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Audio file not found: {target}")
    return decode_audio_bytes(
        target.read_bytes(), sample_rate=sample_rate, channels=channels
    )


def write_audio_file(
    path: str | Path,
    audio: np.ndarray,
    *,
    format: str | None = None,
    sample_rate: int = 48000,
) -> tuple[str, int]:
    """Write an audio file and return (sha256, byte_count)."""
    target = Path(path)
    fmt = (format or target.suffix.lstrip(".") or "wav").lower()
    data = encode_audio(audio, format=fmt, sample_rate=sample_rate)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return sha256_bytes(data), len(data)
