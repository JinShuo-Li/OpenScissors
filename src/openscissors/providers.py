"""Optional local analysis providers: ASR adapters and speaker attribution.

Nothing here runs while opening a project or reading a manifest. ASR invokes
only an explicitly selected local executable and model; missing tools return an
actionable error instead of installing or downloading anything.
"""

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import nullcontext
from fractions import Fraction
from pathlib import Path

import numpy as np

from .cache import active_job
from .edit import AnalysisEdit
from .observations import is_stale

PROVIDER_VERSION = "1"
SPEAKER_PROVIDER = "speaker-cluster"
SPEAKER_VERSION = "1"
ASR_PROVIDERS = ("whisper-cli", "whisper")
_ENV_KEEP = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LD_LIBRARY_PATH",
    "XDG_CACHE_HOME",
    "SYSTEMROOT",
)


class _Callable:
    """Small NumPy callable coercion to reject bools and non-finite values."""

    def __init__(self, name: str):
        self.name = name

    def number(self, value, *, low=None, high=None, integer=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{self.name} must be a number")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{self.name} must be finite")
        result = int(value) if integer else float(value)
        if integer and result != value:
            raise ValueError(f"{self.name} must be an integer")
        if low is not None and result < low:
            raise ValueError(f"{self.name} must be at least {low}")
        if high is not None and result > high:
            raise ValueError(f"{self.name} must be at most {high}")
        return result

    def positive_int(self, value):
        return self.number(value, low=1, high=1_000_000_000, integer=True)


def _check_language(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value):
        raise ValueError("language must be a short code such as en, zh or auto")
    return value


def _sanitized_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in _ENV_KEEP if key in os.environ}


def _resolve_executable(explicit, *, provider: str) -> str:
    candidates = []
    if explicit is not None:
        if not isinstance(explicit, (str, Path)) or not str(explicit).strip():
            raise ValueError("executable must be a non-empty path")
        candidates.append(str(explicit))
    env_name = (
        "OPENSCISSORS_WHISPER_CLI"
        if provider == "whisper-cli"
        else "OPENSCISSORS_WHISPER"
    )
    if os.environ.get(env_name):
        candidates.append(os.environ[env_name])
    if os.environ.get("OPENSCISSORS_ASR_EXECUTABLE"):
        candidates.append(os.environ["OPENSCISSORS_ASR_EXECUTABLE"])
    candidates.extend(
        ("whisper-cli", "whisper-cpp") if provider == "whisper-cli" else ("whisper",)
    )
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve())
        found = shutil.which(candidate)
        if found:
            return str(Path(found).resolve())
    label = "whisper.cpp whisper-cli (or whisper-cpp)" if provider == "whisper-cli" else "openai-whisper whisper"
    raise ValueError(
        f"No {label} executable found. Install one and pass executable= or set "
        f"{env_name}, or choose another provider."
    )


def _resolve_model(provider: str, explicit) -> tuple[str, str]:
    if explicit is not None:
        if not isinstance(explicit, (str, Path)) or not str(explicit).strip():
            raise ValueError("model must be a model file for whisper-cli or a name/path for whisper")
        raw = str(explicit)
    else:
        raw = (
            os.environ.get("OPENSCISSORS_ASR_MODEL")
            or os.environ.get("WHISPER_MODEL")
            or ""
        ).strip()
    if provider == "whisper-cli":
        if not raw:
            raise ValueError(
                "whisper-cli requires model=<path/to/ggml.bin> or OPENSCISSORS_ASR_MODEL"
            )
        path = Path(raw).expanduser()
        if not path.is_file():
            raise ValueError(f"whisper-cli model file does not exist: {raw}")
        return str(path.resolve()), str(path.resolve())
    if not raw:
        raw = "base"
    path = Path(raw).expanduser()
    if (path.suffix or os.sep in raw) and not path.is_file():
        raise ValueError(f"whisper model file does not exist: {raw}")
    return raw, str(path.resolve()) if path.is_file() else raw


def _run_checked(command, *, timeout: float, cwd=None) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=_sanitized_environment(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"ASR provider timed out after {timeout:g} seconds") from exc
    except OSError as exc:
        raise ValueError(f"ASR provider failed to start: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "")[-3000:]
        raise ValueError(f"ASR provider failed with exit {result.returncode}: {detail}")
    return result


def _extract_audio(source: Path, target: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFmpeg is required to prepare mono 16 kHz audio for ASR")
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(source),
                "-vn",
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(target),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=600,
            env=_sanitized_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Audio extraction for ASR failed: {exc}") from exc
    if result.returncode:
        raise ValueError(
            "Audio extraction for ASR failed: "
            + (result.stderr or result.stdout or "")[-1500:]
        )


def _confidence(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return round(max(0.0, min(1.0, number)), 4)


def _milliseconds(value) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("ASR offsets must be numeric milliseconds")
    if not math.isfinite(float(value)):
        raise ValueError("ASR offsets must be finite")
    return Fraction(str(value)) / 1000


def _token_is_special(text: str) -> bool:
    stripped = text.strip()
    return not stripped or (stripped.startswith("[") and stripped.endswith("]") and "_" in stripped)


def _whisper_cpp_tokens(tokens, fallback_confidence):
    words = []
    current = None
    for token in tokens:
        if not isinstance(token, dict):
            continue
        text = str(token.get("text", ""))
        if _token_is_special(text):
            continue
        offsets = token.get("offsets")
        if not isinstance(offsets, dict):
            offsets = {}
        start_ms = offsets.get("from")
        end_ms = offsets.get("to")
        if start_ms is None or end_ms is None:
            continue
        start = _milliseconds(start_ms)
        end = _milliseconds(end_ms)
        if end <= start:
            end = start + Fraction(1, 100)
        if current is None or text.startswith(" "):
            if current is not None:
                words.append(current)
            current = {
                "start": start,
                "end": end,
                "text": text.strip(),
                "confidence": _confidence(token.get("p")) if token.get("p") is not None else fallback_confidence,
            }
        else:
            current["text"] += text
            current["end"] = end
            p = _confidence(token.get("p")) if token.get("p") is not None else None
            if p is not None and current["confidence"] is not None:
                current["confidence"] = round((current["confidence"] + p) / 2, 4)
    if current is not None:
        words.append(current)
    return [
        {**word, "text": word["text"].strip()}
        for word in words
        if word["text"].strip()
    ]


def _parse_whisper_cpp(path: Path, word_timestamps: bool):
    if not path.is_file():
        raise ValueError("whisper-cli did not produce the expected JSON output")
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid whisper-cli JSON output") from exc
    entries = data.get("transcription") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("whisper-cli JSON output is missing transcription entries")
    items = []
    granularity = "segments"
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        offsets = entry.get("offsets") if isinstance(entry.get("offsets"), dict) else {}
        tokens = entry.get("tokens")
        token_items = []
        if word_timestamps and isinstance(tokens, list) and tokens:
            confidence = None
            token_items = _whisper_cpp_tokens(tokens, confidence)
        if token_items:
            granularity = "words"
            items.extend(token_items)
            continue
        text = str(entry.get("text", "")).strip()
        if not text:
            continue
        start_ms, end_ms = offsets.get("from"), offsets.get("to")
        if start_ms is None or end_ms is None:
            continue
        start = _milliseconds(start_ms)
        end = _milliseconds(end_ms)
        if end <= start:
            end = start + Fraction(1, 100)
        items.append(
            {
                "start": start,
                "end": end,
                "text": text,
                "confidence": None,
            }
        )
    return items, granularity


def _parse_openai_whisper(path: Path, word_timestamps: bool):
    if not path.is_file():
        raise ValueError("whisper did not produce the expected JSON output")
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid whisper JSON output") from exc
    segments = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(segments, list):
        raise ValueError("whisper JSON output is missing segments")
    items = []
    granularity = "segments"
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        words = segment.get("words")
        if word_timestamps and isinstance(words, list) and words:
            granularity = "words"
            for word in words:
                if not isinstance(word, dict):
                    continue
                text = str(word.get("word", "")).strip()
                if not text:
                    continue
                start = _seconds_value(word.get("start"))
                end = _seconds_value(word.get("end"))
                if end <= start:
                    end = start + Fraction(1, 100)
                items.append(
                    {
                        "start": start,
                        "end": end,
                        "text": text,
                        "confidence": _confidence(word.get("probability")),
                    }
                )
            continue
        text = str(segment.get("text", "")).strip()
        if not text:
            continue
        start = _seconds_value(segment.get("start"))
        end = _seconds_value(segment.get("end"))
        if end <= start:
            end = start + Fraction(1, 100)
        items.append(
            {
                "start": start,
                "end": end,
                "text": text,
                "confidence": _confidence(segment.get("confidence")),
            }
        )
    return items, granularity


def _seconds_value(value) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("ASR timestamps must be numeric seconds")
    if not math.isfinite(float(value)):
        raise ValueError("ASR timestamps must be finite")
    return Fraction(str(max(0.0, float(value))))


def _available_asr() -> dict:
    result = {}
    for provider in ASR_PROVIDERS:
        try:
            executable = _resolve_executable(None, provider=provider)
        except ValueError:
            executable = None
        env_name = (
            "OPENSCISSORS_WHISPER_CLI"
            if provider == "whisper-cli"
            else "OPENSCISSORS_WHISPER"
        )
        result[provider] = {
            "available": executable is not None,
            "executable": executable,
            "env": env_name,
            "description": (
                "whisper.cpp CLI with an explicit local model file"
                if provider == "whisper-cli"
                else "OpenAI Whisper Python CLI with a local or named model"
            ),
        }
    return {
        "asr": result,
        "speakers": {
            "provider": SPEAKER_PROVIDER,
            "available": True,
            "description": "Built-in deterministic spectral clustering over speech or word spans",
        },
        "visual_search": {
            "available": True,
            "description": "Built-in local color-histogram and perceptual-hash frame index",
        },
    }


def available_providers() -> dict:
    """Report local provider configuration without executing binaries or models."""
    return _available_asr()


def _cache_path(directory: Path, fingerprint: str, stream: str, provider: str, version: str, settings: str) -> Path:
    key = __import__("hashlib").sha256(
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
    return directory / f"{key}.json"


def _read_cache(path: Path, *, fingerprint, stream, provider, version, settings):
    if not path.is_file():
        return None, {}
    try:
        stored = json.loads(path.read_text(encoding="utf8"))
        if (
            stored.get("fingerprint") == fingerprint
            and stored.get("stream") == stream
            and stored.get("provider") == provider
            and stored.get("version") == version
            and stored.get("settings") == settings
        ):
            from .analysis import _item_from_json

            return [_item_from_json(item) for item in stored["items"]], stored.get("details", {})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, {}


def _write_cache(path: Path, *, fingerprint, stream, provider, version, settings, items, details):
    from .analysis import _item_to_json

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fingerprint": fingerprint,
        "stream": stream,
        "provider": provider,
        "version": version,
        "settings": settings,
        "items": [_item_to_json(item) for item in items],
        "details": details,
    }
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".json") as temp:
        temp.write(json.dumps(payload, sort_keys=True).encode())
        temp.flush()
        os.fsync(temp.fileno())
        temp_path = temp.name
    try:
        os.replace(temp_path, path)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def _asset_path(asset, root: Path) -> Path:
    if asset.kind != "media" or not asset.path:
        raise ValueError("This provider requires a recorded media asset")
    path = Path(asset.path)
    if not path.is_absolute():
        path = root / path
    return path.resolve(strict=True)


def transcribe_analysis(
    project,
    root: Path | str,
    asset_id: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    executable: str | None = None,
    language: str | None = None,
    word_timestamps: bool = False,
    threads: int | None = None,
    timeout: float = 3600,
    cache: bool = True,
) -> dict:
    """Transcribe an asset with an explicitly configured local ASR executable."""
    from .analysis import _fingerprint, _materialize

    root = Path(root)
    asset = project.asset(asset_id)
    if "audio" not in asset.streams:
        raise ValueError(f"Asset {asset_id} has no audio stream")
    if not isinstance(word_timestamps, bool):
        raise ValueError("word_timestamps must be true or false")
    language = _check_language(language)
    checker = _Callable("threads")
    threads_value = None if threads is None else checker.positive_int(threads)
    timeout_value = checker.number(timeout, low=1, high=86400)
    if provider is None:
        provider = os.environ.get("OPENSCISSORS_ASR_PROVIDER") or ""
    if provider == "":
        for candidate in ASR_PROVIDERS:
            try:
                _resolve_executable(None, provider=candidate)
            except ValueError:
                continue
            provider = candidate
            break
    if provider not in ASR_PROVIDERS:
        raise ValueError(
            f"Choose ASR provider: {' or '.join(ASR_PROVIDERS)}"
        )
    resolved_executable = _resolve_executable(executable, provider=provider)
    model_arg, resolved_model = _resolve_model(provider, model)
    path = _asset_path(asset, root)
    fingerprint = _fingerprint(asset, path)
    options = {
        "executable": resolved_executable,
        "model": model_arg,
        "language": language,
        "word_timestamps": word_timestamps,
        "threads": threads_value,
    }
    settings = json.dumps(options, sort_keys=True, separators=(",", ":"))
    directory = root / ".osc" / "analysis"
    cache_path = _cache_path(directory, fingerprint, "audio", provider, PROVIDER_VERSION, settings)
    raw_items = None
    details = {}
    cached = False
    context = active_job(root, "analysis") if cache else nullcontext()
    with context:
        if cache:
            raw_items, details = _read_cache(
                cache_path,
                fingerprint=fingerprint,
                stream="audio",
                provider=provider,
                version=PROVIDER_VERSION,
                settings=settings,
            )
            cached = raw_items is not None
        if raw_items is None:
            with tempfile.TemporaryDirectory(prefix="openscissors-asr-") as temp:
                temp_dir = Path(temp)
                if provider == "whisper-cli":
                    wav = temp_dir / "audio.wav"
                    _extract_audio(path, wav)
                    output_prefix = temp_dir / "output"
                    command = [
                        resolved_executable,
                        "-m",
                        resolved_model,
                        "-f",
                        str(wav),
                        "-l",
                        language or "auto",
                        "-of",
                        str(output_prefix),
                        "-np",
                    ]
                    if threads_value is not None:
                        command.extend(["-t", str(threads_value)])
                    if word_timestamps:
                        command.extend(["-ojf", "-ml", "1", "-sow"])
                    else:
                        command.append("-oj")
                    _run_checked(command, timeout=timeout_value, cwd=temp_dir)
                    raw_items, granularity = _parse_whisper_cpp(
                        output_prefix.with_suffix(".json"), word_timestamps
                    )
                else:
                    output_dir = temp_dir / "out"
                    output_dir.mkdir()
                    command = [
                        resolved_executable,
                        str(path),
                        "--model",
                        resolved_model,
                        "--output_format",
                        "json",
                        "--output_dir",
                        str(output_dir),
                    ]
                    if language:
                        command.extend(["--language", language])
                    if threads_value is not None:
                        command.extend(["--threads", str(threads_value)])
                    if word_timestamps:
                        command.extend(["--word_timestamps", "True"])
                    _run_checked(command, timeout=timeout_value, cwd=temp_dir)
                    raw_items, granularity = _parse_openai_whisper(
                        output_dir / f"{path.stem}.json", word_timestamps
                    )
            details = {
                "provider": provider,
                "executable": resolved_executable,
                "model": model_arg,
                "language": language,
                "word_timestamps": word_timestamps,
                "granularity": granularity,
                "segments": len(raw_items),
            }
            if cache:
                _write_cache(
                    cache_path,
                    fingerprint=fingerprint,
                    stream="audio",
                    provider=provider,
                    version=PROVIDER_VERSION,
                    settings=settings,
                    items=raw_items,
                    details=details,
                )
    observations = _materialize(
        asset_id,
        provider,
        PROVIDER_VERSION,
        settings,
        "audio",
        "word",
        fingerprint,
        raw_items,
    )
    edit_op = AnalysisEdit(
        asset=asset_id,
        stream="audio",
        provider=provider,
        version=PROVIDER_VERSION,
        settings=settings,
        observations=observations,
        replace=True,
    )
    return {
        "revision": project.revision,
        "asset": asset_id,
        "kind": "words",
        "stream": "audio",
        "provider": provider,
        "version": PROVIDER_VERSION,
        "settings": settings,
        "options": {
            **options,
            "executable": resolved_executable,
            "model": model_arg,
            "timeout": timeout_value,
        },
        "fingerprint": fingerprint,
        "cached": cached,
        "count": len(observations),
        "details": details,
        "observations": [item.model_dump(mode="json") for item in observations],
        "operations": [edit_op.model_dump(mode="json")],
    }


def _mel_weights(rate: int = 16000, n_fft: int = 512, n_mels: int = 20, fmin=50, fmax=8000):
    def hz_to_mel(hz):
        return 2595.0 * np.log10(1.0 + hz / 700.0)

    def mel_to_hz(mel):
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)

    low = hz_to_mel(fmin)
    high = hz_to_mel(min(fmax, rate / 2))
    points = mel_to_hz(np.linspace(low, high, n_mels + 2))
    bins = np.floor((n_fft + 1) * points / rate).astype(int)
    bins = np.clip(bins, 0, n_fft // 2)
    weights = np.zeros((n_mels, n_fft // 2 + 1))
    for index in range(n_mels):
        left, center, right = bins[index], bins[index + 1], bins[index + 2]
        if center == left:
            center = min(center + 1, n_fft // 2)
        if right == center:
            right = min(right + 1, n_fft // 2)
        if center > left:
            weights[index, left:center] = (np.arange(left, center) - left) / (center - left)
        if right > center:
            weights[index, center:right] = (right - np.arange(center, right)) / (right - center)
    return weights


_MEL = _mel_weights()


def _chunk_features(slice_samples: np.ndarray, rate: int) -> np.ndarray | None:
    if slice_samples.size < 16:
        return None
    n_fft = 512
    hop = 256
    if slice_samples.size < n_fft:
        padded = np.zeros(n_fft)
        padded[: slice_samples.size] = slice_samples
        frames = padded[None, :]
    else:
        frames = np.lib.stride_tricks.sliding_window_view(slice_samples, n_fft)[::hop]
    windowed = frames * np.hanning(n_fft)
    magnitude = np.abs(np.fft.rfft(windowed, axis=1))
    power = magnitude * magnitude
    mel = np.log(power @ _MEL.T + 1e-10)
    log_mel = mel.mean(axis=0)
    if not np.any(magnitude > 1e-9):
        return None
    freqs = np.linspace(0, rate / 2, magnitude.shape[1])
    total_energy = power.sum(axis=1) + 1e-10
    centroid = (power * freqs).sum(axis=1) / total_energy
    cumulative = np.cumsum(power, axis=1)
    rolloff_bins = np.argmax(cumulative >= 0.85 * cumulative[:, -1:], axis=1)
    rolloff = freqs[rolloff_bins]
    flatness = np.exp(np.mean(np.log(power + 1e-10), axis=1)) / (
        np.mean(power, axis=1) + 1e-10
    )
    centered = slice_samples - slice_samples.mean()
    zcr = np.mean(np.abs(np.diff(np.signbit(centered).astype(np.int8)))) if slice_samples.size > 1 else 0.0
    features = np.concatenate(
        [
            log_mel,
            [
                float(np.mean(centroid / (rate / 2))),
                float(np.mean(rolloff / (rate / 2))),
                float(np.mean(flatness)),
                float(zcr),
            ],
        ]
    )
    return features.astype(np.float64)


def _pairwise_distances(matrix: np.ndarray) -> np.ndarray:
    diff = matrix[:, None, :] - matrix[None, :, :]
    return np.sqrt(np.maximum(0.0, np.sum(diff * diff, axis=2)))


def _farthest_centers(matrix: np.ndarray, count: int) -> list[int]:
    mean = matrix.mean(axis=0)
    distances = np.sum((matrix - mean) ** 2, axis=1)
    chosen = [int(np.argmax(distances))]
    while len(chosen) < count:
        dmin = np.min(
            np.stack([np.sum((matrix - matrix[index]) ** 2, axis=1) for index in chosen]),
            axis=0,
        )
        dmin[chosen] = -1
        chosen.append(int(np.argmax(dmin)))
    return chosen


def _kmeans(matrix: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
    centers = matrix[_farthest_centers(matrix, k)].copy()
    labels = np.zeros(len(matrix), dtype=int)
    for _ in range(100):
        distances = np.stack(
            [np.sum((matrix - center) ** 2, axis=1) for center in centers], axis=1
        )
        new_labels = np.argmin(distances, axis=1)
        # Reassign empty clusters deterministically to the farthest point.
        for cluster in range(k):
            if not np.any(new_labels == cluster):
                own = distances[np.arange(len(matrix)), new_labels]
                order = np.argsort(-own, kind="stable")
                for candidate in order:
                    counts = np.bincount(new_labels, minlength=k)
                    if counts[new_labels[candidate]] > 1:
                        new_labels[candidate] = cluster
                        break
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for cluster in range(k):
            members = matrix[labels == cluster]
            if len(members):
                centers[cluster] = members.mean(axis=0)
    return labels, centers


def _silhouette(matrix: np.ndarray, labels: np.ndarray) -> float:
    unique = sorted(set(int(value) for value in labels))
    if len(unique) < 2:
        return 1.0
    distances = _pairwise_distances(matrix)
    scores = []
    for index in range(len(matrix)):
        own = labels[index]
        same = labels == own
        a = float(distances[index, same].sum() / max(1, same.sum() - 1)) if same.sum() > 1 else 0.0
        b = min(
            float(distances[index, labels == other].mean())
            for other in unique
            if other != own
        )
        denominator = max(a, b)
        scores.append(0.0 if denominator <= 1e-12 else (b - a) / denominator)
    return float(np.mean(scores)) if scores else 0.0


def _choose_clusters(matrix: np.ndarray, *, speakers, max_speakers):
    count = len(matrix)
    if count == 0:
        return np.zeros(0, dtype=int), 1, 1.0
    if speakers is not None:
        if speakers > count:
            raise ValueError(
                f"Cannot form {speakers} speakers from only {count} speech chunks"
            )
        labels, _ = _kmeans(matrix, speakers)
        return labels, speakers, _silhouette(matrix, labels)
    if count < 2 or max_speakers < 2:
        return np.zeros(count, dtype=int), 1, 1.0
    best = (np.zeros(count, dtype=int), 1, 1.0)
    best_score = 0.0
    upper = min(max_speakers, count)
    for k in range(2, upper + 1):
        labels, _ = _kmeans(matrix, k)
        sizes = np.bincount(labels, minlength=k)
        if sizes.min() < max(1, int(0.05 * count)):
            continue
        score = _silhouette(matrix, labels)
        if score > best_score:
            best_score = score
            best = (labels, k, score)
    if best_score < 0.35:
        return np.zeros(count, dtype=int), 1, 1.0
    return best


def _source_intervals(project, asset_id: str):
    words = [
        item
        for item in project.observations
        if item.kind == "word"
        and item.asset == asset_id
        and item.end is not None
        and not is_stale(project, item)
    ]
    if words:
        words.sort(key=lambda item: (item.start, item.end, item.id))
        return "words", [(item.start, item.end) for item in words]
    speech = [
        item
        for item in project.observations
        if item.kind == "speech"
        and item.asset == asset_id
        and item.end is not None
        and not is_stale(project, item)
    ]
    if speech:
        speech.sort(key=lambda item: (item.start, item.end, item.id))
        return "speech", [(item.start, item.end) for item in speech]
    return "vad", []


def _subdivide(intervals, chunk_seconds: float):
    chunks = []
    for start, end in intervals:
        cursor = float(start)
        limit = float(end)
        while cursor < limit - 1e-9:
            right = min(limit, cursor + chunk_seconds)
            if right > cursor:
                chunks.append((Fraction(str(round(cursor, 6))), Fraction(str(round(right, 6)))))
            cursor = right
    return chunks


def _speaker_cache_settings(options: dict, source_kind: str, source_digest: str) -> str:
    return json.dumps(
        {**options, "source_kind": source_kind, "source_digest": source_digest},
        sort_keys=True,
        separators=(",", ":"),
    )


def _observations_digest(project, asset_id: str) -> str:
    import hashlib

    payload = []
    for item in sorted(project.observations, key=lambda value: value.id):
        if item.asset != asset_id:
            continue
        payload.append(
            {
                "id": item.id,
                "kind": item.kind,
                "start": str(item.start),
                "end": None if item.end is None else str(item.end),
                "provider": item.provider,
                "version": item.version,
                "settings": item.settings,
                "fingerprint": item.fingerprint,
            }
        )
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()
    ).hexdigest()[:24]


def diarize_analysis(
    project,
    root: Path | str,
    asset_id: str,
    *,
    speakers: int | None = None,
    max_speakers: int = 4,
    chunk_ms: int = 800,
    max_gap_ms: int = 350,
    min_turn_ms: int = 50,
    cache: bool = True,
) -> dict:
    """Assign speaker turns by deterministic spectral clustering of local audio."""
    from .analysis import _decode_audio, _detect_speech, _fingerprint, _materialize

    root = Path(root)
    asset = project.asset(asset_id)
    if "audio" not in asset.streams:
        raise ValueError(f"Asset {asset_id} has no audio stream")
    checker = _Callable("speakers")
    fixed = None if speakers is None else checker.number(speakers, low=1, high=32, integer=True)
    max_count = checker.number(max_speakers, low=1, high=32, integer=True)
    chunk_value = checker.number(chunk_ms, low=100, high=10000, integer=True)
    gap_value = checker.number(max_gap_ms, low=0, high=10000, integer=True)
    turn_value = checker.number(min_turn_ms, low=0, high=10000, integer=True)
    if fixed is not None and fixed > max_count:
        raise ValueError("speakers cannot exceed max_speakers")
    options = {
        "speakers": fixed,
        "max_speakers": max_count,
        "chunk_ms": chunk_value,
        "max_gap_ms": gap_value,
        "min_turn_ms": turn_value,
    }
    path = _asset_path(asset, root)
    fingerprint = _fingerprint(asset, path)
    source_kind, intervals = _source_intervals(project, asset_id)
    source_digest = _observations_digest(project, asset_id)
    settings = _speaker_cache_settings(options, source_kind, source_digest)
    directory = root / ".osc" / "analysis"
    cache_path = _cache_path(
        directory, fingerprint, "audio", SPEAKER_PROVIDER, SPEAKER_VERSION, settings
    )
    raw_items = None
    details = {}
    cached = False
    context = active_job(root, "analysis") if cache else nullcontext()
    with context:
        if cache:
            raw_items, details = _read_cache(
                cache_path,
                fingerprint=fingerprint,
                stream="audio",
                provider=SPEAKER_PROVIDER,
                version=SPEAKER_VERSION,
                settings=settings,
            )
            cached = raw_items is not None
        if raw_items is None:
            rate = 16000
            samples = _decode_audio(path, rate)
            if source_kind == "vad":
                speech_items, _ = _detect_speech(
                    samples,
                    rate,
                    {"frame_ms": 20, "min_speech_ms": 80, "min_gap_ms": 120},
                )
                raw_intervals = [
                    (item["start"], item["end"])
                    for item in speech_items
                    if item.get("end") is not None
                ]
                if not raw_intervals and samples.size:
                    raw_intervals = [(Fraction(0), Fraction(samples.size, rate))]
                chunks = _subdivide(raw_intervals, chunk_value / 1000)
                source_kind = "vad"
            elif source_kind == "words":
                chunks = [
                    (start, end)
                    for start, end in intervals
                    if end > start and float(end - start) >= 0.01
                ]
            else:
                chunks = _subdivide(intervals, chunk_value / 1000)
            duration = Fraction(samples.size, rate)
            entries = []
            for start, end in chunks:
                start = max(Fraction(0), start)
                end = min(duration, end)
                if end <= start:
                    continue
                first_sample = int(round(float(start) * rate))
                last_sample = int(round(float(end) * rate))
                if last_sample <= first_sample:
                    last_sample = min(samples.size, first_sample + 1)
                features = _chunk_features(samples[first_sample:last_sample], rate)
                if features is None:
                    continue
                entries.append((start, end, features))
            if entries:
                raw_matrix = np.stack([item[2] for item in entries])
                std = raw_matrix.std(axis=0)
                mean = raw_matrix.mean(axis=0)
                matrix = (raw_matrix - mean) / np.where(std > 1e-9, std, 1.0)
                labels, used_k, silhouette = _choose_clusters(
                    matrix, speakers=fixed, max_speakers=max_count
                )
                if used_k > 1:
                    distances = _pairwise_distances(matrix)
                    sample_scores = []
                    for index in range(len(matrix)):
                        own = labels[index]
                        same = labels == own
                        a = (
                            float(distances[index, same].sum() / max(1, same.sum() - 1))
                            if same.sum() > 1
                            else 0.0
                        )
                        b = min(
                            float(distances[index, labels == other].mean())
                            for other in set(int(v) for v in labels)
                            if other != own
                        )
                        denominator = max(a, b)
                        sample_scores.append(
                            0.5 if denominator <= 1e-12 else 0.5 + 0.5 * (b - a) / denominator
                        )
                    confidences = [
                        round(max(0.0, min(1.0, value)), 4) for value in sample_scores
                    ]
                else:
                    confidences = [1.0] * len(entries)
                first_seen = {}
                ordered = sorted(range(len(entries)), key=lambda i: (entries[i][0], entries[i][1], i))
                for index in ordered:
                    raw_label = int(labels[index])
                    if raw_label not in first_seen:
                        first_seen[raw_label] = len(first_seen) + 1
                turns = []
                for index in ordered:
                    start, end, _ = entries[index]
                    speaker = f"speaker-{first_seen[int(labels[index])]}"
                    confidence = confidences[index]
                    if (
                        turns
                        and turns[-1]["speaker"] == speaker
                        and start <= turns[-1]["end"] + Fraction(gap_value, 1000)
                    ):
                        turns[-1]["end"] = max(turns[-1]["end"], end)
                        turns[-1]["confidence"] = round(
                            (turns[-1]["confidence"] + confidence) / 2, 4
                        )
                    else:
                        turns.append(
                            {
                                "start": start,
                                "end": end,
                                "text": "",
                                "speaker": speaker,
                                "confidence": confidence,
                            }
                        )
                raw_items = [
                    item
                    for item in turns
                    if (item["end"] - item["start"]) * 1000 >= turn_value
                ]
                details = {
                    "provider": SPEAKER_PROVIDER,
                    "method": "spectral-kmeans",
                    "source": source_kind,
                    "chunks": len(entries),
                    "speakers": max((first_seen.values()), default=0),
                    "silhouette": round(silhouette, 4),
                    "labels": [f"speaker-{n}" for n in range(1, max(first_seen.values(), default=0) + 1)],
                }
            else:
                raw_items = []
                details = {
                    "provider": SPEAKER_PROVIDER,
                    "method": "spectral-kmeans",
                    "source": source_kind,
                    "chunks": 0,
                    "speakers": 0,
                    "silhouette": 1.0,
                    "labels": [],
                }
            if cache:
                _write_cache(
                    cache_path,
                    fingerprint=fingerprint,
                    stream="audio",
                    provider=SPEAKER_PROVIDER,
                    version=SPEAKER_VERSION,
                    settings=settings,
                    items=raw_items,
                    details=details,
                )
    observations = _materialize(
        asset_id,
        SPEAKER_PROVIDER,
        SPEAKER_VERSION,
        settings,
        "audio",
        "speech",
        fingerprint,
        raw_items,
    )
    edit_op = AnalysisEdit(
        asset=asset_id,
        stream="audio",
        provider=SPEAKER_PROVIDER,
        version=SPEAKER_VERSION,
        settings=settings,
        observations=observations,
        replace=True,
    )
    return {
        "revision": project.revision,
        "asset": asset_id,
        "kind": "speakers",
        "stream": "audio",
        "provider": SPEAKER_PROVIDER,
        "version": SPEAKER_VERSION,
        "settings": settings,
        "options": options,
        "fingerprint": fingerprint,
        "cached": cached,
        "count": len(observations),
        "details": details,
        "observations": [item.model_dump(mode="json") for item in observations],
        "operations": [edit_op.model_dump(mode="json")],
    }
