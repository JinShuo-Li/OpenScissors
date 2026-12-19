"""Local media loading for native scenes. Paths stay inside the project root."""

from __future__ import annotations

import hashlib
import math
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from ..video import Reader


class AssetError(ValueError):
    """A declared scene asset is missing, unsafe or cannot be decoded."""


def resolve_asset_path(asset, root: Path | str) -> Path:
    """Resolve a declared asset path and reject escapes outside the project root."""
    base = Path(root).resolve()
    candidate = (base / asset.path).resolve()
    if not candidate.is_relative_to(base):
        raise AssetError(f"Scene asset {asset.id} escapes the project root: {asset.path}")
    if not candidate.is_file():
        raise AssetError(f"Missing scene asset {asset.id}: {asset.path}")
    if asset.fingerprint is not None:
        digest = hashlib.file_digest(candidate.open("rb"), "sha256").hexdigest()
        if digest != asset.fingerprint:
            raise AssetError(
                f"Scene asset {asset.id} fingerprint mismatch: expected "
                f"{asset.fingerprint}, found {digest}"
            )
    return candidate


def _load_rgba(path: Path) -> np.ndarray:
    try:
        with Image.open(path) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise AssetError(
                    f"Animated image {path.name} requires an animated_image asset"
                )
            oriented = ImageOps.exif_transpose(image).convert("RGBA")
            return np.asarray(oriented).copy()
    except AssetError:
        raise
    except Exception as exc:  # Pillow raises several decoder-specific errors.
        raise AssetError(f"Cannot decode image {path.name}: {exc}") from exc


def _load_animated(path: Path) -> tuple[tuple[np.ndarray, ...], tuple[int, ...]]:
    frames: list[np.ndarray] = []
    durations: list[int] = []
    try:
        with Image.open(path) as image:
            count = getattr(image, "n_frames", 1)
            for index in range(count):
                image.seek(index)
                frames.append(np.asarray(image.convert("RGBA")).copy())
                durations.append(max(1, int(image.info.get("duration", 100))))
    except Exception as exc:
        raise AssetError(f"Cannot decode animated image {path.name}: {exc}") from exc
    if not frames:
        raise AssetError(f"Animated image {path.name} has no frames")
    return tuple(frames), tuple(durations)


def _decode_audio(path: Path, sample_rate: int) -> np.ndarray:
    import av

    try:
        with av.open(str(path)) as container:
            if not container.streams.audio:
                raise AssetError(f"Audio asset has no audio stream: {path.name}")
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format="flt", layout="mono", rate=sample_rate)
            chunks: list[np.ndarray] = []
            for frame in container.decode(stream):
                for resampled in resampler.resample(frame):
                    array = resampled.to_ndarray()
                    chunks.append(np.asarray(array, dtype=np.float32).reshape(-1).copy())
            for resampled in resampler.resample(None):
                array = resampled.to_ndarray()
                chunks.append(np.asarray(array, dtype=np.float32).reshape(-1).copy())
    except AssetError:
        raise
    except Exception as exc:
        raise AssetError(f"Cannot decode audio {path.name}: {exc}") from exc
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks)


class MediaCache:
    """Per-render cache of decoders, images, animated frames and audio samples."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self._stack = ExitStack()
        self._readers: dict[Path, Reader] = {}
        self._images: dict[Path, np.ndarray] = {}
        self._animated: dict[Path, tuple[tuple[np.ndarray, ...], tuple[int, ...]]] = {}
        self._audio: dict[tuple[Path, int], np.ndarray] = {}
        self._durations: dict[Path, float] = {}
        self._resolved: dict[tuple[str, str, str | None], Path] = {}
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self._stack.close()
            self.closed = True

    def __enter__(self) -> MediaCache:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def resolve(self, asset) -> Path:
        """Resolve and fingerprint-check a scene asset once per cache lifetime."""
        key = (asset.id, asset.path, asset.fingerprint)
        cached = self._resolved.get(key)
        if cached is None:
            cached = resolve_asset_path(asset, self.root)
            self._resolved[key] = cached
        return cached

    def reader(self, path: Path) -> Reader:
        reader = self._readers.get(path)
        if reader is None:
            try:
                reader = Reader(self._stack, path)
            except Exception as exc:
                raise AssetError(f"Cannot open video {path.name}: {exc}") from exc
            self._readers[path] = reader
        return reader

    def video_frame(self, path: Path, seconds: Fraction, mode: str = "nearest") -> np.ndarray:
        if self.closed:
            raise RuntimeError("Media cache is closed")
        try:
            return self.reader(path).sample(seconds, mode)
        except AssetError:
            raise
        except Exception as exc:
            raise AssetError(f"Cannot decode video frame at {float(seconds):.3f}s: {exc}") from exc

    def video_duration(self, path: Path) -> float:
        cached = self._durations.get(path)
        if cached is not None:
            return cached
        container = self.reader(path).file
        if container.duration is not None:
            seconds = container.duration / 1_000_000
        else:
            stream = self.reader(path).stream
            if stream.duration is not None and stream.time_base is not None:
                seconds = float(stream.duration * stream.time_base)
            else:
                seconds = 0.0
        self._durations[path] = seconds
        return seconds

    def image(self, path: Path) -> np.ndarray:
        cached = self._images.get(path)
        if cached is None:
            cached = _load_rgba(path)
            self._images[path] = cached
        return cached

    def animated(
        self, path: Path
    ) -> tuple[tuple[np.ndarray, ...], tuple[int, ...]]:
        cached = self._animated.get(path)
        if cached is None:
            cached = _load_animated(path)
            self._animated[path] = cached
        return cached

    def audio(self, path: Path, sample_rate: int = 48000) -> np.ndarray:
        key = (path, sample_rate)
        cached = self._audio.get(key)
        if cached is None:
            cached = _decode_audio(path, sample_rate)
            self._audio[key] = cached
        return cached

    def waveform_window(
        self,
        path: Path,
        start_seconds: float,
        duration_seconds: float,
        bars: int,
        *,
        mode: str = "window",
        sample_rate: int = 48000,
    ) -> np.ndarray:
        samples = self.audio(path, sample_rate)
        if samples.size == 0:
            return np.zeros(bars, dtype=np.float32)
        if mode == "full":
            portion = samples
        else:
            start = max(0, round(start_seconds * sample_rate))
            length = max(1, round(duration_seconds * sample_rate))
            end = min(samples.size, start + length)
            portion = np.zeros(length, dtype=np.float32)
            if start < samples.size:
                chunk = samples[start:end]
                portion[: chunk.size] = chunk
        peak = float(np.max(np.abs(samples))) or 1.0
        edges = np.linspace(0, portion.size, bars + 1)
        values = np.zeros(bars, dtype=np.float32)
        for index in range(bars):
            a, b = int(edges[index]), max(int(edges[index]) + 1, int(edges[index + 1]))
            segment = portion[a:min(b, portion.size)]
            if segment.size:
                values[index] = min(1.0, float(np.max(np.abs(segment))) / peak)
        return values

    def spectrum_window(
        self,
        path: Path,
        start_seconds: float,
        duration_seconds: float,
        bands: int,
        *,
        scale: str = "log",
        min_db: float = -72.0,
        sample_rate: int = 48000,
    ) -> np.ndarray:
        samples = self.audio(path, sample_rate)
        if samples.size == 0:
            return np.zeros(bands, dtype=np.float32)
        start = max(0, round(start_seconds * sample_rate))
        length = max(1, round(duration_seconds * sample_rate))
        portion = np.zeros(length, dtype=np.float32)
        if start < samples.size:
            chunk = samples[start : min(samples.size, start + length)]
            portion[: chunk.size] = chunk
        if length < 2048:
            padded = np.zeros(2048, dtype=np.float32)
            padded[:length] = portion
            portion = padded
        window = np.hanning(portion.size).astype(np.float32)
        spectrum = np.abs(np.fft.rfft(portion * window))
        normalization = max(1e-9, float(np.sum(window)) / 2.0)
        magnitudes = spectrum / normalization
        frequencies = np.fft.rfftfreq(portion.size, d=1.0 / sample_rate)
        nyquist = sample_rate / 2.0
        if scale == "log" and nyquist > 20:
            low = 20.0
            edges = np.geomspace(low, nyquist, bands + 1)
        else:
            edges = np.linspace(0.0, nyquist, bands + 1)
        result = np.zeros(bands, dtype=np.float32)
        for index in range(bands):
            low, high = edges[index], edges[index + 1]
            mask = (frequencies >= low) & (
                frequencies <= high if index == bands - 1 else frequencies < high
            )
            if not np.any(mask):
                nearest = int(np.argmin(np.abs(frequencies - (low + high) / 2)))
                magnitude = float(magnitudes[nearest])
            else:
                magnitude = float(np.sqrt(np.mean(magnitudes[mask] ** 2)))
            db = 20.0 * math.log10(max(magnitude, 1e-12))
            result[index] = min(1.0, max(0.0, (db - min_db) / (0.0 - min_db)))
        return result
