"""Waveform and filmstrip media endpoints for DeskSession."""

from __future__ import annotations

import hashlib
import io
import math
import os
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import numpy as np
from PIL import Image

from .. import inspection
from ..live import (
    LiveError,
    _json_range,
    _sha256_text,
)
from ..timing import FrameRange
from ..wav import WavFormatError, read_pcm_wav
from ._constants import DESK_FILMSTRIP_FORMAT, DESK_PROTOCOL, DESK_WAVEFORM_FORMAT


class _DeskMediaMixin:
    def _waveform_audio_active(self, seq, window: FrameRange, solo) -> bool:
        tracks = [
            track
            for track in seq.tracks
            if track.kind == "audio"
            and not track.muted
            and (solo is None or track.id == solo)
        ]
        return any(
            clip.enabled
            and clip.span.start < window.end
            and clip.span.end > window.start
            for track in tracks
            for clip in track.clips
        )


    def _waveform_cache_key(
        self, digest: str, sequence_name: str, window: FrameRange, solo
    ) -> str:
        raw = (
            f"{digest}:{sequence_name}:{window.start}:{window.end}:{solo or ''}"
        )
        return _sha256_text(raw)[:24]


    def _render_waveform_wav(
        self,
        project,
        seq,
        sequence_name: str,
        digest: str,
        window: FrameRange,
        solo,
    ) -> Path:
        key = self._waveform_cache_key(digest, sequence_name, window, solo)
        directory = self._artifact_path("waveform")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{key}.wav"
        if target.is_file():
            return target
        temp = directory / f".{key}.{uuid4().hex}.tmp.wav"
        try:
            inspection._audio(
                project, seq, self.root, window, temp, solo, overwrite=True
            )
            os.replace(temp, target)
        except Exception as exc:
            try:
                temp.unlink()
            except OSError:
                pass
            raise LiveError(
                500, "waveform_failed", f"Could not render waveform audio: {exc}"
            ) from exc
        return target


    def _decode_waveform(self, path: Path, bins: int) -> dict:
        try:
            pcm = read_pcm_wav(path)
        except (OSError, WavFormatError) as exc:
            raise LiveError(
                500, "waveform_failed", f"Could not decode waveform audio: {exc}"
            ) from exc
        channels = pcm.channels
        sample_width = pcm.sample_width
        sample_rate = pcm.sample_rate
        raw = pcm.data
        if channels <= 0:
            raise LiveError(500, "waveform_failed", "Waveform audio has no channels")
        if sample_width == 3:
            octets = np.frombuffer(raw, dtype=np.uint8)
            usable = (octets.size // 3) * 3
            triples = octets[:usable].reshape(-1, 3)
            values = (
                triples[:, 0].astype(np.int32)
                | (triples[:, 1].astype(np.int32) << 8)
                | (triples[:, 2].astype(np.int32) << 16)
            )
            values = (values << 8) >> 8
            samples = values.astype(np.float64) / 8388608.0
        elif sample_width == 2:
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
        elif sample_width == 1:
            samples = (
                np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0
            ) / 128.0
        else:
            raise LiveError(
                500,
                "waveform_failed",
                f"Unsupported waveform sample width: {sample_width}",
            )
        sample_total = samples.size // channels
        samples = samples[: sample_total * channels].reshape(sample_total, channels)
        total = int(sample_total)
        if total == 0:
            peak_db = [-120.0] * min(bins, 1)
            rms_db = [-120.0] * min(bins, 1)
            return {
                "sample_rate": sample_rate,
                "channels": channels,
                "samples": 0,
                "bins": len(peak_db),
                "peak_db": peak_db,
                "rms_db": rms_db,
                "silent": True,
            }
        actual_bins = min(bins, total)
        magnitude = np.max(np.abs(samples), axis=1)
        energy = np.mean(samples * samples, axis=1)
        edges = np.linspace(0, total, actual_bins + 1).astype(np.int64)
        peak_db = []
        rms_db = []
        for index in range(actual_bins):
            start = int(edges[index])
            end = int(edges[index + 1])
            if end <= start:
                peak = 0.0
                rms_value = 0.0
            else:
                peak = float(np.max(magnitude[start:end]))
                rms_value = float(math.sqrt(float(np.mean(energy[start:end]))))
            peak_db.append(
                round(20 * math.log10(max(peak, 1e-6)), 4)
            )
            rms_db.append(
                round(20 * math.log10(max(rms_value, 1e-6)), 4)
            )
        silent = max(peak_db) <= -120.0
        return {
            "sample_rate": sample_rate,
            "channels": channels,
            "samples": total,
            "bins": actual_bins,
            "peak_db": peak_db,
            "rms_db": rms_db,
            "silent": silent,
        }


    def waveform(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        bins: int = 256,
        solo: str | None = None,
    ) -> dict:
        if isinstance(bins, bool) or not isinstance(bins, int) or not 8 <= bins <= 4096:
            raise LiveError(
                400,
                "invalid_query",
                "bins must be an integer between 8 and 4096",
            )
        if solo is not None and not isinstance(solo, str):
            raise LiveError(400, "invalid_query", "solo must be a track id")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            name, seq = self._sequence_or_404(project, sequence)
            range_obj = self._resolve_window(
                seq, name, start=start, end=end, window=window
            )
            if solo is not None:
                available = [
                    track.id
                    for track in seq.tracks
                    if track.kind == "audio" and not track.muted
                ]
                if solo not in available:
                    raise LiveError(
                        400,
                        "invalid_query",
                        f"Unknown or muted audio track: {solo}",
                    )
            cache_key = (
                self._waveform_cache_key(digest, name, range_obj, solo)
                + f":{bins}"
            )
            cached = self._waveforms.get(cache_key)
            if cached is None:
                if not self._waveform_audio_active(seq, range_obj, solo):
                    cached = {
                        "sample_rate": seq.sample_rate,
                        "channels": 2,
                        "samples": seq.sample_at(range_obj.end)
                        - seq.sample_at(range_obj.start),
                        "bins": bins,
                        "peak_db": [-120.0] * bins,
                        "rms_db": [-120.0] * bins,
                        "silent": True,
                    }
                else:
                    wav_path = self._render_waveform_wav(
                        project, seq, name, digest, range_obj, solo
                    )
                    cached = self._decode_waveform(wav_path, bins)
                if len(self._waveforms) >= 64:
                    self._waveforms.pop(next(iter(self._waveforms)))
                self._waveforms[cache_key] = cached
            return {
                "format": DESK_WAVEFORM_FORMAT,
                "protocol": DESK_PROTOCOL,
                "revision": revision,
                "digest": digest,
                "sequence": name,
                "window": _json_range(range_obj),
                "sample_rate": cached["sample_rate"],
                "channels": cached["channels"],
                "bins": cached["bins"],
                "requested_bins": bins,
                "samples": cached["samples"],
                "start_sample": seq.sample_at(range_obj.start),
                "end_sample": seq.sample_at(range_obj.end),
                "peak_db": list(cached["peak_db"]),
                "rms_db": list(cached["rms_db"]),
                "silent": cached["silent"],
            }


    def _filmstrip_frames(
        self, window: FrameRange, count: int
    ) -> list[int]:
        if count == 1 or window.length == 1:
            return [window.start]
        if window.length < count:
            return list(range(window.start, window.end))
        span = window.length - 1
        slots = count - 1
        return [
            window.start + (index * span) // slots for index in range(count)
        ]


    def filmstrip(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        count: int = 8,
        width: int = 160,
    ) -> dict:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 32:
            raise LiveError(
                400, "invalid_query", "count must be an integer between 1 and 32"
            )
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or not 32 <= width <= 1024
        ):
            raise LiveError(
                400,
                "invalid_query",
                "width must be an integer between 32 and 1024",
            )
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        range_obj = self._resolve_window(
            seq, name, start=start, end=end, window=window
        )
        frames = self._filmstrip_frames(range_obj, count)
        encoded = quote(name, safe="")
        items = [
            {
                "frame": frame,
                "timecode": seq.timecode(frame),
                "time_seconds": float(frame / seq.fps),
                "thumbnail_url": (
                    f"/api/thumbnail/{frame}?sequence={encoded}&w={width}"
                ),
                "frame_url": f"/api/frame/{frame}?sequence={encoded}",
            }
            for frame in frames
        ]
        return {
            "format": DESK_FILMSTRIP_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "window": _json_range(range_obj),
            "fps": float(seq.fps),
            "width": width,
            "count": len(items),
            "requested_count": count,
            "frames": items,
        }


    def filmstrip_png(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        count: int = 8,
        width: int = 160,
        columns: int | None = None,
    ) -> dict:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 32:
            raise LiveError(
                400, "invalid_query", "count must be an integer between 1 and 32"
            )
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or not 32 <= width <= 1024
        ):
            raise LiveError(
                400,
                "invalid_query",
                "width must be an integer between 32 and 1024",
            )
        if columns is not None and (
            isinstance(columns, bool)
            or not isinstance(columns, int)
            or not 1 <= columns <= 32
        ):
            raise LiveError(
                400,
                "invalid_query",
                "columns must be an integer between 1 and 32",
            )
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            name, seq = self._sequence_or_404(project, sequence)
            range_obj = self._resolve_window(
                seq, name, start=start, end=end, window=window
            )
            frames = self._filmstrip_frames(range_obj, count)
            column_count = columns if columns is not None else len(frames)
            column_count = max(1, min(column_count, len(frames)))
            key = _sha256_text(
                f"{digest}:{name}:{range_obj.start}:{range_obj.end}:{count}:"
                f"{width}:{column_count}"
            )[:24]
            cached = self._filmstrips.get(key)
            if cached is None:
                images = []
                for frame in frames:
                    artifact = self.thumbnail_artifact(
                        frame, sequence=name, width=width
                    )
                    with Image.open(io.BytesIO(artifact["data"])) as image:
                        images.append(image.convert("RGB"))
                cell_width, cell_height = images[0].size
                gap = 2
                rows = (len(images) + column_count - 1) // column_count
                sheet = Image.new(
                    "RGB",
                    (
                        column_count * cell_width + gap * (column_count - 1),
                        rows * cell_height + gap * (rows - 1),
                    ),
                    (17, 17, 17),
                )
                for index, image in enumerate(images):
                    row, column = divmod(index, column_count)
                    sheet.paste(
                        image,
                        (
                            column * (cell_width + gap),
                            row * (cell_height + gap),
                        ),
                    )
                buffer = io.BytesIO()
                sheet.save(buffer, format="PNG")
                data = buffer.getvalue()
                etag = hashlib.sha256(data).hexdigest()
                directory = self._artifact_path("filmstrips")
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / f"{key}.png"
                temp = directory / f".{key}.{uuid4().hex}.tmp.png"
                try:
                    temp.write_bytes(data)
                    os.replace(temp, target)
                except OSError as exc:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise LiveError(
                        500, "filmstrip_failed", f"Could not store filmstrip: {exc}"
                    ) from exc
                cached = {
                    "data": data,
                    "etag": etag,
                    "width": sheet.width,
                    "height": sheet.height,
                    "frame_count": len(images),
                }
                if len(self._filmstrips) >= 32:
                    self._filmstrips.pop(next(iter(self._filmstrips)))
                self._filmstrips[key] = cached
            return {
                "data": cached["data"],
                "etag": cached["etag"],
                "content_type": "image/png",
                "width": cached["width"],
                "height": cached["height"],
                "frames": frames,
                "frame_count": cached["frame_count"],
                "revision": revision,
                "digest": digest,
                "sequence": name,
                "window": _json_range(range_obj),
            }

