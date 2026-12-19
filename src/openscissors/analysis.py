"""Local observation import, deterministic detection and fingerprint-keyed cache."""

import hashlib
import json
import math
import os
import subprocess
import tempfile
from contextlib import nullcontext
from fractions import Fraction
from pathlib import Path

import av
import cv2
import numpy as np

from .cache import active_job
from .edit import AnalysisEdit
from .model import Asset, Observation, Project

KINDS = {
    "speech": ("audio", "vad", "speech"),
    "beats": ("audio", "beat-grid", "beat"),
    "onsets": ("audio", "onset", "beat"),
    "shots": ("video", "shot-cut", "shot"),
}

DEFAULTS = {
    "speech": {"frame_ms": 20, "min_speech_ms": 80, "min_gap_ms": 120},
    "beats": {"min_bpm": 60, "max_bpm": 200, "min_gap_ms": 80},
    "onsets": {"min_gap_ms": 80},
    "shots": {"threshold": 0.35, "min_shot_frames": 2},
}


def _number(value, name: str, *, low=None, high=None, integer=False) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Analysis option {name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Analysis option {name} must be finite")
    if integer:
        if int(value) != value:
            raise ValueError(f"Analysis option {name} must be an integer")
        result: float | int = int(value)
    else:
        result = float(value)
    if low is not None and result < low:
        raise ValueError(f"Analysis option {name} must be at least {low}")
    if high is not None and result > high:
        raise ValueError(f"Analysis option {name} must be at most {high}")
    return result


def _resolve_options(kind: str, options: dict) -> dict:
    allowed = DEFAULTS[kind]
    unknown = sorted(set(options) - set(allowed))
    if unknown:
        raise ValueError(f"Unknown analysis option for {kind}: {unknown[0]}")
    resolved = dict(allowed)
    resolved.update(options)
    if kind == "speech":
        resolved["frame_ms"] = _number(resolved["frame_ms"], "frame_ms", low=1, high=1000, integer=True)
        resolved["min_speech_ms"] = _number(
            resolved["min_speech_ms"], "min_speech_ms", low=1, high=60000, integer=True
        )
        resolved["min_gap_ms"] = _number(
            resolved["min_gap_ms"], "min_gap_ms", low=0, high=60000, integer=True
        )
    elif kind in ("beats", "onsets"):
        resolved["min_gap_ms"] = _number(
            resolved["min_gap_ms"], "min_gap_ms", low=1, high=10000, integer=True
        )
        if kind == "beats":
            resolved["min_bpm"] = _number(
                resolved["min_bpm"], "min_bpm", low=20, high=400, integer=True
            )
            resolved["max_bpm"] = _number(
                resolved["max_bpm"], "max_bpm", low=20, high=400, integer=True
            )
            if resolved["min_bpm"] >= resolved["max_bpm"]:
                raise ValueError("min_bpm must be below max_bpm")
    else:
        resolved["threshold"] = _number(
            resolved["threshold"], "threshold", low=0.01, high=1.0
        )
        resolved["min_shot_frames"] = _number(
            resolved["min_shot_frames"], "min_shot_frames", low=1, high=100000, integer=True
        )
    return resolved


def _fraction(value: object) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("Use seconds as a number or rational string")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Observation times must be finite")
        return Fraction(str(value))
    return Fraction(value)


def _path_for(asset: Asset, root: Path) -> Path:
    if asset.kind != "media" or not asset.path:
        raise ValueError("Analysis requires a recorded media asset")
    return (root / asset.path).resolve(strict=True)


def _fingerprint(asset: Asset, path: Path) -> str:
    if asset.info.fingerprint:
        return asset.info.fingerprint
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _decode_audio(path: Path, rate: int) -> np.ndarray:
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(rate),
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
    )
    if result.returncode:
        raise ValueError(f"Audio decode failed: {result.stderr.decode(errors='replace')[-1000:]}")
    samples = np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)
    if not samples.size:
        raise ValueError("Audio stream is empty")
    return samples


def _detect_speech(samples: np.ndarray, rate: int, options: dict):
    frame_ms = options["frame_ms"]
    frame = max(1, round(rate * frame_ms / 1000))
    count = samples.size // frame
    if count == 0:
        return [], {"threshold": 0.0}
    blocks = samples[: count * frame].reshape(count, frame)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    peak = float(np.percentile(rms, 99))
    floor = float(np.percentile(rms, 10))
    if peak <= 1e-8:
        return [], {"threshold": 0.0}
    threshold = max(floor * 4.0, peak * 0.08) if floor < peak * 0.5 else peak * 0.5
    active = rms > threshold
    runs = []
    start = None
    for index, flag in enumerate(active):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            runs.append([start, index])
            start = None
    if start is not None:
        runs.append([start, count])
    min_speech = max(1, round(options["min_speech_ms"] * rate / 1000 / frame))
    runs = [run for run in runs if run[1] - run[0] >= min_speech]
    gap = max(0, round(options["min_gap_ms"] * rate / 1000 / frame))
    merged = []
    for run in runs:
        if merged and run[0] - merged[-1][1] <= gap:
            merged[-1][1] = run[1]
        else:
            merged.append(run)
    items = []
    for first, last in merged:
        segment = rms[first:last]
        confidence = float(np.clip(float(segment.mean()) / peak, 0, 1))
        items.append(
            {
                "start": Fraction(first * frame, rate),
                "end": Fraction(last * frame, rate),
                "text": "",
                "speaker": "",
                "confidence": round(confidence, 4),
            }
        )
    return items, {"threshold": round(threshold, 6), "regions": len(items)}


def _spectral_flux(samples: np.ndarray, hop: int = 128, n_fft: int = 512):
    if samples.size < n_fft:
        padded = np.zeros(n_fft)
        padded[: samples.size] = samples
    else:
        padded = samples
    frames = np.lib.stride_tricks.sliding_window_view(padded, n_fft)[::hop]
    window = np.hanning(n_fft)
    magnitude = np.abs(np.fft.rfft(frames * window, axis=1))
    logmag = np.log1p(100 * magnitude)
    flux = np.zeros(len(frames))
    if len(frames) > 1:
        flux[1:] = np.maximum(0, np.diff(logmag, axis=0)).sum(axis=1)
    return flux, hop, n_fft


def _onset_peaks(flux: np.ndarray, rate: int, hop: int, n_fft: int, min_gap_ms: int):
    if flux.size == 0 or float(flux.max()) <= 1e-12:
        return []
    median = float(np.median(flux))
    peak = float(np.percentile(flux, 99))
    if peak <= median:
        return []
    threshold = median + 0.25 * (peak - median)
    min_frames = max(1, round(min_gap_ms * rate / 1000 / hop))
    candidates = []
    for index in range(1, len(flux) - 1):
        if (
            flux[index] > flux[index - 1]
            and flux[index] >= flux[index + 1]
            and flux[index] > threshold
        ):
            candidates.append((index, float(flux[index])))
    accepted = []
    for index, strength in sorted(candidates, key=lambda item: item[1], reverse=True):
        if all(abs(index - other) >= min_frames for other, _ in accepted):
            accepted.append((index, strength))
    accepted.sort()
    return [
        {
            "index": index,
            "start": Fraction(index * hop + n_fft // 2, rate).limit_denominator(10_000_000),
            "strength": float(np.clip(strength / peak, 0, 1)),
        }
        for index, strength in accepted
    ]


def _detect_onsets(samples: np.ndarray, rate: int, options: dict):
    flux, hop, n_fft = _spectral_flux(samples)
    peaks = _onset_peaks(flux, rate, hop, n_fft, options["min_gap_ms"])
    items = [
        {
            "start": peak["start"],
            "end": None,
            "text": "",
            "speaker": "",
            "confidence": round(peak["strength"], 4),
        }
        for peak in peaks
    ]
    return items, {"onsets": len(items)}


def _detect_beats(samples: np.ndarray, rate: int, options: dict):
    flux, hop, n_fft = _spectral_flux(samples)
    peaks = _onset_peaks(flux, rate, hop, n_fft, options["min_gap_ms"])
    if not peaks:
        return [], {"bpm": None, "onsets": 0}
    duration = Fraction(samples.size, rate)
    times = [float(peak["start"]) for peak in peaks]
    strengths = [peak["strength"] for peak in peaks]
    if len(peaks) == 1:
        items = [
            {
                "start": peaks[0]["start"],
                "end": None,
                "text": "",
                "speaker": "",
                "confidence": round(strengths[0], 4),
            }
        ]
        return items, {"bpm": None, "onsets": 1}
    mean = flux - flux.mean()
    size = 1 << (2 * len(mean) - 1).bit_length()
    spectrum = np.fft.rfft(mean, size)
    autocorr = np.fft.irfft(spectrum * np.conj(spectrum), size)
    min_lag = max(1, round(rate * 60 / options["max_bpm"] / hop))
    max_lag = min(len(flux) - 1, round(rate * 60 / options["min_bpm"] / hop))
    if max_lag <= min_lag:
        return [], {"bpm": None, "onsets": len(peaks)}
    lag = int(np.argmax(autocorr[min_lag : max_lag + 1])) + min_lag
    period = lag * hop / rate

    def score_phase(phase):
        return sum(
            max(0.0, 1.0 - abs(t - (phase + round((t - phase) / period) * period)) / (0.15 * period))
            for t in times
        )

    phase = max((t % period for t in times), key=score_phase)
    for _ in range(2):
        labels = []
        observed = []
        for moment in times:
            label = round((moment - phase) / period)
            residual = abs(moment - (phase + label * period))
            if residual <= 0.25 * period:
                labels.append(label)
                observed.append(moment)
        if len(labels) >= 2:
            matrix = np.vstack([labels, np.ones(len(labels))]).T
            slope, intercept = np.linalg.lstsq(matrix, observed, rcond=None)[0]
            candidate_period = float(slope)
            bpm = 60 / candidate_period if candidate_period > 0 else 0
            if options["min_bpm"] * 0.9 <= bpm <= options["max_bpm"] * 1.1:
                period = candidate_period
                phase = float(intercept % period)
    bpm = 60.0 / period
    first, last = times[0], times[-1]
    start_k = math.ceil((first - 0.25 * period - phase) / period)
    end_k = math.floor((last + 0.25 * period - phase) / period)
    items = []
    for k in range(start_k, end_k + 1):
        moment = phase + k * period
        if moment < -1e-9 or moment > float(duration) + 1e-9:
            continue
        distance = min(abs(moment - t) for t in times)
        confidence = 1.0 if distance <= 0.25 * period else 0.5
        stamp = Fraction(round(max(0.0, moment) * 1_000_000), 1_000_000)
        items.append(
            {
                "start": stamp,
                "end": None,
                "text": "",
                "speaker": "",
                "confidence": confidence,
            }
        )
    return items, {"bpm": round(bpm, 3), "onsets": len(peaks)}


def _frame_histogram(image: np.ndarray) -> np.ndarray:
    small = cv2.resize(image, (64, 36), interpolation=cv2.INTER_AREA)
    hist, _ = np.histogramdd(
        small.reshape(-1, 3).astype(np.float32),
        bins=(8, 8, 8),
        range=((0, 256), (0, 256), (0, 256)),
    )
    return (hist / max(1.0, hist.sum())).ravel()


def _detect_shots(path: Path, asset: Asset, options: dict):
    if not asset.info.fps:
        raise ValueError(f"Shot detection requires a video frame rate on {asset.id}")
    threshold = options["threshold"]
    min_shot = options["min_shot_frames"]
    boundaries = []
    previous_hist = None
    previous_small = None
    previous_time = None
    frame_index = 0
    reformatter = av.video.reformatter.VideoReformatter()
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        origin = stream.start_time or 0
        for frame in container.decode(stream):
            rgb = reformatter.reformat(frame, format="rgb24").to_ndarray()
            hist = _frame_histogram(rgb)
            small = cv2.resize(rgb, (64, 36), interpolation=cv2.INTER_AREA).astype(np.float32)
            if frame.pts is not None:
                stamp = Fraction(int(frame.pts - origin) * int(stream.time_base.numerator), int(stream.time_base.denominator))
            else:
                stamp = Fraction(frame_index, 1) / asset.info.fps
            if previous_hist is not None:
                hist_distance = float(1.0 - np.minimum(previous_hist, hist).sum())
                pixel_distance = float(np.mean(np.abs(previous_small - small)) / 255.0)
                score = 0.6 * hist_distance + 0.4 * pixel_distance
                if score >= threshold and frame_index - (boundaries[-1]["frame"] if boundaries else 0) >= min_shot:
                    boundaries.append(
                        {"frame": frame_index, "at": stamp, "score": round(score, 4)}
                    )
            previous_hist = hist
            previous_small = small
            previous_time = stamp
            frame_index += 1
    duration = asset.duration if asset.duration is not None else (
        previous_time + Fraction(1, 1) / asset.info.fps if previous_time is not None else None
    )
    if duration is None or duration <= 0:
        return [], {"cuts": 0, "bpm": None}
    items = []
    cursor = Fraction(0)
    for boundary in boundaries:
        moment = boundary["at"]
        if cursor < moment < duration:
            items.append(
                {
                    "start": cursor,
                    "end": moment,
                    "text": "",
                    "speaker": "",
                    "confidence": boundary["score"],
                }
            )
            cursor = moment
    items.append(
        {
            "start": cursor,
            "end": duration,
            "text": "",
            "speaker": "",
            "confidence": 1.0,
        }
    )
    return items, {"cuts": len(boundaries), "shots": len(items)}


def _item_to_json(item: dict) -> dict:
    return {
        "start": str(item["start"]),
        "end": None if item.get("end") is None else str(item["end"]),
        "text": item.get("text", ""),
        "speaker": item.get("speaker", ""),
        "confidence": item.get("confidence"),
    }


def _item_from_json(item: dict) -> dict:
    return {
        "start": Fraction(item["start"]),
        "end": None if item.get("end") is None else Fraction(item["end"]),
        "text": item.get("text", ""),
        "speaker": item.get("speaker", ""),
        "confidence": item.get("confidence"),
    }


def _materialize(
    asset_id: str,
    provider: str,
    version: str,
    settings: str,
    stream: str,
    observation_kind: str,
    fingerprint: str,
    items: list[dict],
) -> tuple[Observation, ...]:
    fragment = "".join(char if char.isalnum() or char in "._-" else "-" for char in provider)
    observations = []
    for index, item in enumerate(items):
        keyword = (
            {}
            if observation_kind == "beat"
            else {"end": item["end"]}
        )
        observations.append(
            Observation(
                id=f"{asset_id}.{fragment}.{index:04d}",
                kind=observation_kind,
                asset=asset_id,
                stream=stream,
                start=item["start"],
                text=item.get("text", ""),
                speaker=item.get("speaker", ""),
                confidence=item.get("confidence"),
                provider=provider,
                version=version,
                settings=settings,
                fingerprint=fingerprint,
                manual=False,
                **keyword,
            )
        )
    return tuple(observations)


def analyze_asset(
    project: Project,
    root: Path | str,
    asset_id: str,
    kind: str,
    *,
    cache: bool = True,
    **options,
) -> dict:
    if kind in ("words", "speakers"):
        import inspect

        from . import providers

        function = (
            providers.transcribe_analysis if kind == "words" else providers.diarize_analysis
        )
        allowed = set(inspect.signature(function).parameters) - {
            "project",
            "root",
            "asset_id",
            "cache",
        }
        unknown = sorted(set(options) - allowed)
        if unknown:
            raise ValueError(f"Unknown analysis option for {kind}: {unknown[0]}")
        return function(project, root, asset_id, cache=cache, **options)
    if kind not in KINDS:
        raise ValueError("Choose speech, beats, onsets, shots, words or speakers")
    root = Path(root)
    stream, provider, observation_kind = KINDS[kind]
    version = "1"
    asset = project.asset(asset_id)
    if stream not in asset.streams:
        raise ValueError(f"Asset {asset_id} has no {stream} stream")
    path = _path_for(asset, root)
    fingerprint = _fingerprint(asset, path)
    resolved = _resolve_options(kind, options)
    settings = json.dumps(resolved, sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(
        json.dumps(
            {
                "fingerprint": fingerprint,
                "stream": stream,
                "provider": provider,
                "version": version,
                "settings": settings,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    directory = root / ".osc" / "analysis"
    cache_path = directory / f"{key}.json"
    raw_items = None
    details = {}
    cached = False
    context = active_job(root, "analysis") if cache else nullcontext()
    with context:
        if cache and cache_path.is_file():
            try:
                stored = json.loads(cache_path.read_text(encoding="utf8"))
                if (
                    stored.get("fingerprint") == fingerprint
                    and stored.get("stream") == stream
                    and stored.get("provider") == provider
                    and stored.get("version") == version
                    and stored.get("settings") == settings
                ):
                    raw_items = [_item_from_json(item) for item in stored["items"]]
                    details = stored.get("details", {})
                    cached = True
            except (OSError, ValueError, KeyError, TypeError):
                raw_items = None
        if raw_items is None:
            if stream == "audio":
                samples = _decode_audio(path, 22050 if kind in ("beats", "onsets") else 16000)
                rate = 22050 if kind in ("beats", "onsets") else 16000
                if kind == "speech":
                    raw_items, details = _detect_speech(samples, rate, resolved)
                elif kind == "onsets":
                    raw_items, details = _detect_onsets(samples, rate, resolved)
                else:
                    raw_items, details = _detect_beats(samples, rate, resolved)
            else:
                raw_items, details = _detect_shots(path, asset, resolved)
            if cache:
                directory.mkdir(parents=True, exist_ok=True)
                payload = {
                    "fingerprint": fingerprint,
                    "stream": stream,
                    "provider": provider,
                    "version": version,
                    "settings": settings,
                    "items": [_item_to_json(item) for item in raw_items],
                    "details": details,
                }
                with tempfile.NamedTemporaryFile(
                    dir=directory, delete=False, suffix=".json"
                ) as temp:
                    temp.write(json.dumps(payload, sort_keys=True).encode())
                    temp.flush()
                    os.fsync(temp.fileno())
                    temp_path = temp.name
                try:
                    os.replace(temp_path, cache_path)
                finally:
                    Path(temp_path).unlink(missing_ok=True)
    observations = _materialize(
        asset_id,
        provider,
        version,
        settings,
        stream,
        observation_kind,
        fingerprint,
        raw_items,
    )
    edit_op = AnalysisEdit(
        asset=asset_id,
        stream=stream,
        provider=provider,
        version=version,
        settings=settings,
        observations=observations,
        replace=True,
    )
    return {
        "revision": project.revision,
        "asset": asset_id,
        "kind": kind,
        "stream": stream,
        "provider": provider,
        "version": version,
        "settings": settings,
        "options": resolved,
        "fingerprint": fingerprint,
        "cached": cached,
        "count": len(observations),
        "details": details,
        "observations": [item.model_dump(mode="json") for item in observations],
        "operations": [edit_op.model_dump(mode="json")],
    }


def _subtitle_entries(path: Path, kind: str) -> list[dict]:
    import pysubs2

    data = pysubs2.load(str(path), encoding="utf-8-sig")
    entries = []
    for line in data:
        if line.is_comment or line.is_drawing or not line.plaintext.strip():
            continue
        if line.end <= line.start:
            raise ValueError("Subtitle cues need positive duration")
        entries.append(
            {
                "kind": kind,
                "start": Fraction(line.start, 1000),
                "end": Fraction(line.end, 1000),
                "text": line.plaintext,
                "speaker": line.name or "",
            }
        )
    return entries


def _json_entries(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict):
        for key in ("observations", "items", "words", "cues"):
            if key in data:
                data = data[key]
                break
        else:
            raise ValueError("JSON observation file expects an observations list")
    if not isinstance(data, list):
        raise ValueError("JSON observation file expects a list of records")
    entries = []
    for record in data:
        if not isinstance(record, dict):
            raise ValueError("Each imported observation must be a JSON object")
        entry = dict(record)
        if entry.get("kind") not in ("word", "speech", "beat", "shot"):
            raise ValueError("Imported observations need kind word, speech, beat or shot")
        if "start" not in entry:
            for alias in ("at", "time", "source_start"):
                if alias in entry:
                    entry["start"] = entry[alias]
                    break
        if "start" not in entry:
            raise ValueError("Imported observation is missing start")
        if "end" not in entry:
            for alias in ("source_end",):
                if alias in entry:
                    entry["end"] = entry[alias]
                    break
        entry["start"] = _fraction(entry["start"])
        if entry.get("end") is not None:
            entry["end"] = _fraction(entry["end"])
        if "word" in entry and "text" not in entry:
            entry["text"] = entry["word"]
        entries.append(entry)
    return entries


def import_observations(
    project: Project,
    root: Path | str,
    path: Path | str,
    asset_id: str,
    *,
    provider: str | None = None,
    stream: str | None = None,
    kind: str | None = None,
    version: str = "1",
    settings: str = "",
    replace: bool = True,
) -> dict:
    root = Path(root)
    source = Path(path)
    suffix = source.suffix.lower()
    asset = project.asset(asset_id)
    if provider is None:
        provider = f"import-{suffix.lstrip('.') or 'data'}"
    if suffix in (".srt", ".vtt"):
        if kind is not None and kind not in ("word", "speech"):
            raise ValueError("SRT and VTT imports produce word or speech observations")
        entries = _subtitle_entries(source, kind or "speech")
    elif suffix == ".json":
        entries = _json_entries(source)
    else:
        raise ValueError("Observation import expects a JSON, SRT or VTT path")
    fingerprint = None
    if asset.path:
        candidate = (root / asset.path) if not Path(asset.path).is_absolute() else Path(asset.path)
        if candidate.is_file():
            fingerprint = _fingerprint(asset, candidate.resolve())
        else:
            fingerprint = asset.info.fingerprint
    fragment = "".join(char if char.isalnum() or char in "._-" else "-" for char in provider)
    observations = []
    seen = set()
    for index, entry in enumerate(entries):
        kind_value = entry.get("kind", kind or "speech")
        if kind_value not in ("word", "speech", "beat", "shot"):
            raise ValueError("Observation kind must be word, speech, beat or shot")
        obs_stream = "video" if kind_value == "shot" else "audio"
        if stream is not None and obs_stream != stream:
            raise ValueError(f"{kind_value} observations require the {obs_stream} stream")
        asset_value = entry.get("asset", asset_id)
        if asset_value != asset_id:
            raise ValueError("Imported observations must reference the selected asset")
        identifier = entry.get("id")
        if identifier is None:
            identifier = f"{asset_id}.{fragment}.{index:04d}"
            suffix_index = 1
            while identifier in seen:
                identifier = f"{asset_id}.{fragment}.{index:04d}.{suffix_index}"
                suffix_index += 1
        if identifier in seen:
            raise ValueError(f"Duplicate observation ID: {identifier}")
        seen.add(identifier)
        if kind_value == "beat":
            if entry.get("end") is not None:
                raise ValueError("Beat observations are points; omit end")
            end = None
        else:
            if entry.get("end") is None:
                raise ValueError("Timed imported observations require end")
            end = entry["end"]
        observations.append(
            Observation(
                id=identifier,
                kind=kind_value,
                asset=asset_id,
                stream=obs_stream,
                start=entry["start"],
                end=end,
                text=str(entry.get("text", "")),
                speaker=str(entry.get("speaker", "")),
                confidence=entry.get("confidence"),
                provider=provider,
                version=str(entry.get("version", version)),
                settings=settings,
                fingerprint=fingerprint,
                manual=False,
            )
        )
    groups: dict[str, list[Observation]] = {}
    for observation in observations:
        groups.setdefault(observation.stream, []).append(observation)
    operations = []
    for group_stream, items in groups.items():
        # An imported JSON bundle can mix streams; each source key replaces separately.
        grouped_version = items[0].version
        operations.append(
            AnalysisEdit(
                asset=asset_id,
                stream=group_stream,
                provider=provider,
                version=grouped_version,
                settings=settings,
                observations=tuple(items),
                replace=replace,
            )
        )
    return {
        "revision": project.revision,
        "asset": asset_id,
        "provider": provider,
        "count": len(observations),
        "observations": [item.model_dump(mode="json") for item in observations],
        "operations": [item.model_dump(mode="json") for item in operations],
    }
