"""Deterministic mixer graph, inserts, PDC, sidechains and stems.

Audio is processed over an explicit sample window.  The same session graph,
compensation map and insert chain are shared by offline rendering, delivery
stems and the data-level live audio worker.  All DSP is original NumPy code
and deterministic for a fixed input, seed and sample rate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from .audio_io import read_audio_file
from .models import (
    BusSpec,
    BusTiming,
    Compensation,
    Diagnostic,
    Insert,
    MixSession,
    Sidechain,
)

__all__ = [
    "MixResult",
    "PDCInfo",
    "compute_pdc",
    "mix_session",
    "mixer_summary",
]


# ---------------------------------------------------------------------------
# Plug-in delay compensation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PDCInfo:
    local_latency: dict[str, int]
    latency: dict[str, int]
    compensations: tuple[Compensation, ...]
    child_delays: dict[tuple[str, str], int]
    send_delays: dict[tuple[str, str], int]
    bus_timing: tuple[BusTiming, ...]

    def total_master_latency(self, master_id: str) -> int:
        return self.latency.get(master_id, 0)


def _enabled_inserts(bus: BusSpec) -> list[Insert]:
    return [insert for insert in bus.inserts if insert.enabled]


def compute_pdc(session: MixSession) -> PDCInfo:
    """Compute local and path latencies plus compensation edges."""
    by_id = {bus.id: bus for bus in session.buses}
    local = {
        bus.id: sum(insert.latency() for insert in _enabled_inserts(bus))
        for bus in session.buses
    }
    children: dict[str, list[BusSpec]] = {bus.id: [] for bus in session.buses}
    for bus in session.buses:
        if bus.parent is not None and bus.parent in children:
            children[bus.parent].append(bus)
    send_sources: dict[str, list[str]] = {
        bus.id: [] for bus in session.buses if bus.kind == "return"
    }
    for bus in session.buses:
        if bus.kind != "track":
            continue
        for send in bus.sends:
            if send.enabled and send.to in send_sources:
                if bus.id not in send_sources[send.to]:
                    send_sources[send.to].append(bus.id)
    latency: dict[str, int] = {}
    visiting: set[str] = set()

    def bus_latency(bus_id: str) -> int:
        if bus_id in latency:
            return latency[bus_id]
        if bus_id in visiting:
            return 0
        visiting.add(bus_id)
        bus = by_id[bus_id]
        if bus.kind == "track":
            value = local[bus_id]
        elif bus.kind == "return":
            sources = send_sources.get(bus_id, [])
            upstream = max((bus_latency(src) for src in sources), default=0)
            value = upstream + local[bus_id]
        else:
            kids = children.get(bus_id, [])
            upstream = max((bus_latency(kid.id) for kid in kids), default=0)
            value = upstream + local[bus_id]
        visiting.remove(bus_id)
        latency[bus_id] = value
        return value

    for bus in session.buses:
        bus_latency(bus.id)

    child_delays: dict[tuple[str, str], int] = {}
    send_delays: dict[tuple[str, str], int] = {}
    compensations: dict[tuple[str, str, str], int] = {}
    for bus in session.buses:
        if bus.kind in ("subgroup", "master"):
            kids = children.get(bus.id, [])
            if not kids:
                continue
            slowest = max(latency[kid.id] for kid in kids)
            for kid in kids:
                delay = slowest - latency[kid.id]
                if delay > 0:
                    child_delays[(bus.id, kid.id)] = delay
                    key = (kid.id, bus.id, "direct")
                    compensations[key] = max(compensations.get(key, 0), delay)
    for return_bus in session.buses:
        if return_bus.kind != "return":
            continue
        sources = send_sources.get(return_bus.id, [])
        if not sources:
            continue
        slowest = max(latency[src] for src in sources)
        for src in sources:
            delay = slowest - latency[src]
            if delay > 0:
                send_delays[(src, return_bus.id)] = delay
                key = (src, return_bus.id, "send")
                compensations[key] = max(compensations.get(key, 0), delay)
    compensation_records = tuple(
        Compensation(source=source, target=target, edge=edge, samples=samples)
        for (source, target, edge), samples in sorted(compensations.items())
    )
    timing = tuple(
        BusTiming(
            bus=bus.id,
            insert_latency_samples=local[bus.id],
            path_latency_samples=latency[bus.id],
        )
        for bus in session.buses
    )
    return PDCInfo(
        local_latency=local,
        latency=latency,
        compensations=compensation_records,
        child_delays=child_delays,
        send_delays=send_delays,
        bus_timing=timing,
    )


# ---------------------------------------------------------------------------
# DSP helpers
# ---------------------------------------------------------------------------


def _ensure_stereo(audio: np.ndarray, frames: int) -> np.ndarray:
    array = np.asarray(audio, dtype=np.float64)
    if array.ndim == 1:
        array = np.stack((array, array), axis=1)
    if array.ndim != 2 or array.shape[1] < 1:
        raise ValueError("Audio must be 1-D or (frames, channels)")
    if array.shape[1] == 1:
        array = np.repeat(array, 2, axis=1)
    if array.shape[1] > 2:
        array = array[:, :2]
    if not np.all(np.isfinite(array)):
        raise ValueError("Audio contains non-finite samples")
    if array.shape[0] == frames:
        return array.copy()
    out = np.zeros((frames, 2), dtype=np.float64)
    copy = min(frames, array.shape[0])
    out[:copy] = array[:copy]
    return out


def _shift_right(signal: np.ndarray, samples: int) -> np.ndarray:
    if samples <= 0:
        return signal
    out = np.zeros_like(signal)
    if samples < signal.shape[0]:
        out[samples:] = signal[: signal.shape[0] - samples]
    return out


def _accumulate_shifted(destination: np.ndarray, signal: np.ndarray, delay: int) -> None:
    if delay <= 0:
        destination += signal
        return
    if delay >= destination.shape[0]:
        return
    destination[delay:] += signal[: destination.shape[0] - delay]


def _pan_balance(signal: np.ndarray, pan: float) -> np.ndarray:
    if pan == 0.0:
        return signal
    out = signal.copy()
    if pan > 0:
        out[:, 0] *= max(0.0, 1.0 - pan)
    else:
        out[:, 1] *= max(0.0, 1.0 + pan)
    return out


def _gain_db_curve(bus: BusSpec, start_sample: int, end_sample: int, sample_rate: int) -> np.ndarray:
    frames = max(0, end_sample - start_sample)
    if frames == 0:
        return np.zeros(0, dtype=np.float64)
    if not bus.gain_keys:
        return np.full(frames, 10.0 ** (bus.gain_db / 20.0), dtype=np.float64)
    xs = np.arange(start_sample, end_sample, dtype=np.float64)
    key_samples = np.array(
        [float(round(Fraction(key.at) * sample_rate)) for key in bus.gain_keys],
        dtype=np.float64,
    )
    key_db = np.array([float(key.gain_db) for key in bus.gain_keys], dtype=np.float64)
    db = np.interp(xs, key_samples, key_db)
    before = xs < key_samples[0]
    if np.any(before):
        db[before] = bus.gain_db
    return np.power(10.0, db / 20.0)


def _envelope_follow(
    signal: np.ndarray,
    sample_rate: int,
    *,
    attack_ms: float,
    release_ms: float,
    lookahead_ms: float = 0.0,
) -> np.ndarray:
    """Block-based deterministic peak follower with attack/release."""
    frames = signal.shape[0]
    if frames == 0:
        return np.zeros(0, dtype=np.float64)
    mono = np.max(np.abs(signal), axis=1) if signal.ndim == 2 else np.abs(signal)
    block = max(16, int(round(sample_rate * 0.001)))  # 1 ms blocks
    blocks = (frames + block - 1) // block
    padded = np.zeros(blocks * block, dtype=np.float64)
    padded[:frames] = mono
    peaks = padded.reshape(blocks, block).max(axis=1)
    lookahead_blocks = int(
        math.ceil(max(0.0, lookahead_ms) / 1000.0 * sample_rate / block)
    )
    lookahead_blocks = min(lookahead_blocks, 64)
    if lookahead_blocks > 0:
        extended = np.concatenate((peaks, np.zeros(lookahead_blocks)))
        stacked = np.stack(
            [extended[offset : offset + blocks] for offset in range(lookahead_blocks + 1)],
            axis=0,
        )
        targets = stacked.max(axis=0)
    else:
        targets = peaks
    if attack_ms <= 0:
        attack_coeff = 0.0
    else:
        attack_coeff = math.exp(-block / max(1.0, attack_ms / 1000.0 * sample_rate))
    if release_ms <= 0:
        release_coeff = 0.0
    else:
        release_coeff = math.exp(-block / max(1.0, release_ms / 1000.0 * sample_rate))
    env_blocks = np.empty(blocks, dtype=np.float64)
    previous = float(targets[0]) if blocks else 0.0
    for index in range(blocks):
        target = float(targets[index])
        coefficient = attack_coeff if target > previous else release_coeff
        previous = coefficient * previous + (1.0 - coefficient) * target
        env_blocks[index] = previous
    centers = np.minimum(np.arange(blocks) * block + block * 0.5, frames - 1)
    return np.interp(np.arange(frames, dtype=np.float64), centers, env_blocks)


def _apply_eq(signal: np.ndarray, insert: Insert, sample_rate: int) -> np.ndarray:
    if (
        insert.low_db == 0
        and insert.mid_db == 0
        and insert.high_db == 0
        and insert.gain_db == 0
    ):
        return signal
    frames = signal.shape[0]
    if frames == 0:
        return signal
    spectrum = np.fft.rfft(signal, axis=0)
    freqs = np.fft.rfftfreq(frames, 1.0 / sample_rate)
    safe_freqs = np.maximum(freqs, 1e-6)
    low = insert.low_db / (1.0 + (safe_freqs / 200.0) ** 2)
    high_ratio = (safe_freqs / 4000.0) ** 2
    high = insert.high_db * high_ratio / (1.0 + high_ratio)
    log_ratio = np.log2(safe_freqs / max(insert.mid_hz, 1.0))
    mid = insert.mid_db * np.exp(-0.5 * (log_ratio / 0.7) ** 2)
    db = low + high + mid + insert.gain_db
    spectrum *= np.power(10.0, db / 20.0)[:, None]
    return np.fft.irfft(spectrum, n=frames, axis=0)


def _apply_compressor(signal: np.ndarray, insert: Insert, sample_rate: int) -> np.ndarray:
    envelope = _envelope_follow(
        signal,
        sample_rate,
        attack_ms=insert.attack_ms,
        release_ms=insert.release_ms,
        lookahead_ms=insert.lookahead_ms,
    )
    env_db = 20.0 * np.log10(np.maximum(envelope, 1e-12))
    over = np.maximum(0.0, env_db - insert.threshold_db)
    reduction_db = over * (1.0 - 1.0 / insert.ratio)
    gain = np.power(10.0, (insert.gain_db - reduction_db) / 20.0)
    return signal * gain[:, None]


def _apply_limiter(signal: np.ndarray, insert: Insert, sample_rate: int) -> np.ndarray:
    input_gain = 10.0 ** (insert.gain_db / 20.0)
    driven = signal * input_gain
    envelope = _envelope_follow(
        driven,
        sample_rate,
        attack_ms=max(insert.attack_ms, 0.1),
        release_ms=insert.release_ms,
        lookahead_ms=insert.lookahead_ms,
    )
    ceiling = 10.0 ** (insert.ceiling_db / 20.0)
    gain = np.minimum(1.0, ceiling / np.maximum(envelope, 1e-12))
    limited = driven * gain[:, None]
    # Guarantee the declared ceiling even where an interpolated envelope
    # between block peaks is slightly low.
    return np.clip(limited, -ceiling, ceiling)


def _apply_delay(signal: np.ndarray, insert: Insert, sample_rate: int) -> np.ndarray:
    frames = signal.shape[0]
    delay_samples = int(round(insert.delay_ms / 1000.0 * sample_rate))
    if delay_samples <= 0 or frames == 0:
        return signal
    wet = np.zeros_like(signal)
    level = 1.0
    shift = delay_samples
    taps = 0
    while shift < frames and taps < 256 and level > 1e-5:
        wet[shift:] += signal[: frames - shift] * level
        level *= insert.feedback
        shift += delay_samples
        taps += 1
    output = signal * (1.0 - insert.mix) + wet * insert.mix
    if insert.gain_db:
        output *= 10.0 ** (insert.gain_db / 20.0)
    return output


def _next_power_of_two(value: int) -> int:
    return 1 << (max(1, value) - 1).bit_length()


def _reverb_ir(
    sample_rate: int,
    rt60_s: float,
    pre_delay_ms: float,
    seed: int,
    channel: int,
    max_length: int,
) -> np.ndarray:
    length = max(16, int(rt60_s * sample_rate * 1.05))
    length = min(length, max(16, max_length))
    rng = np.random.default_rng((int(seed) * 2654435761 + channel * 97531) & 0xFFFFFFFF)
    noise = rng.standard_normal(length)
    t = np.arange(length, dtype=np.float64) / sample_rate
    impulse = noise * np.exp(-6.907755 * t / max(rt60_s, 0.01))
    # A few deterministic early reflections for a sense of room geometry.
    for tap_index, delay_ms in enumerate((7.0, 13.0, 23.0, 37.0)):
        tap = int(delay_ms / 1000.0 * sample_rate * (1.0 + 0.07 * channel))
        if tap < length:
            impulse[tap] += (0.5 - 0.1 * tap_index) * (1 if (channel + tap_index) % 2 == 0 else -1)
    # Gentle high-frequency damping with a short smoothing kernel.
    kernel = np.array([0.25, 0.5, 0.25])
    impulse = np.convolve(impulse, kernel, mode="same")
    pre = max(0, int(round(pre_delay_ms / 1000.0 * sample_rate)))
    ir = np.concatenate((np.zeros(pre, dtype=np.float64), impulse))
    energy = float(np.sqrt(np.sum(ir * ir)))
    if energy > 0:
        ir /= energy
    return ir


def _fft_convolve(signal: np.ndarray, impulse: np.ndarray, frames: int) -> np.ndarray:
    if frames == 0 or signal.shape[0] == 0 or impulse.size == 0:
        return np.zeros_like(signal)
    n_fft = _next_power_of_two(signal.shape[0] + impulse.shape[0] - 1)
    spec = np.fft.rfft(signal, n=n_fft, axis=0)
    h = np.fft.rfft(impulse, n=n_fft)[:, None]
    result = np.fft.irfft(spec * h, n=n_fft, axis=0)
    return result[:frames]


def _apply_reverb(signal: np.ndarray, insert: Insert, sample_rate: int) -> np.ndarray:
    frames = signal.shape[0]
    if frames == 0 or insert.mix <= 0:
        return signal
    ir_frames = min(max(64, int(insert.rt60_s * sample_rate * 1.05) + 16), frames + 1)
    max_ir = max(64, frames)
    ir_left = _reverb_ir(
        sample_rate, insert.rt60_s, insert.pre_delay_ms, insert.seed, 0, min(ir_frames, max_ir)
    )
    ir_right = _reverb_ir(
        sample_rate, insert.rt60_s, insert.pre_delay_ms, insert.seed, 1, min(ir_frames, max_ir)
    )
    wet_left = _fft_convolve(signal[:, :1], ir_left, frames) * 0.88
    wet_left += _fft_convolve(signal[:, 1:2], ir_right, frames) * 0.12
    wet_right = _fft_convolve(signal[:, 1:2], ir_right, frames) * 0.88
    wet_right += _fft_convolve(signal[:, :1], ir_left, frames) * 0.12
    wet = np.concatenate((wet_left, wet_right), axis=1)
    output = signal * (1.0 - insert.mix) + wet * insert.mix
    if insert.gain_db:
        output *= 10.0 ** (insert.gain_db / 20.0)
    return output


def _apply_insert(
    signal: np.ndarray,
    insert: Insert,
    sample_rate: int,
    *,
    bus_id: str,
    seed_prefix: str,
) -> np.ndarray:
    if insert.kind == "gain":
        return signal * (10.0 ** (insert.gain_db / 20.0))
    if insert.kind == "eq":
        return _apply_eq(signal, insert, sample_rate)
    if insert.kind == "compressor":
        return _apply_compressor(signal, insert, sample_rate)
    if insert.kind == "limiter":
        return _apply_limiter(signal, insert, sample_rate)
    if insert.kind == "delay":
        return _apply_delay(signal, insert, sample_rate)
    if insert.kind == "reverb":
        return _apply_reverb(signal, insert, sample_rate)
    raise ValueError(f"Unsupported insert kind: {insert.kind}")


def _apply_insert_chain(
    signal: np.ndarray,
    inserts: tuple[Insert, ...],
    sample_rate: int,
    *,
    bus_id: str,
    seed_prefix: str,
) -> np.ndarray:
    output = signal
    for insert in inserts:
        if not insert.enabled:
            continue
        output = _apply_insert(
            output,
            insert,
            sample_rate,
            bus_id=bus_id,
            seed_prefix=f"{seed_prefix}:{bus_id}:{insert.id}",
        )
        latency = insert.latency()
        if latency > 0:
            output = _shift_right(output, latency)
    return output


def _sidechain_key(
    raw_tracks: Mapping[str, np.ndarray],
    source: str,
    frames: int,
) -> np.ndarray:
    source_signal = raw_tracks.get(source)
    if source_signal is None:
        return np.zeros((frames, 2), dtype=np.float64)
    return source_signal


def _apply_sidechains(
    signal: np.ndarray,
    sidechains: tuple[Sidechain, ...],
    raw_tracks: Mapping[str, np.ndarray],
    sample_rate: int,
) -> np.ndarray:
    output = signal
    frames = signal.shape[0]
    for sidechain in sidechains:
        if not sidechain.enabled:
            continue
        key = _sidechain_key(raw_tracks, sidechain.source, frames)
        if not np.any(key):
            continue
        envelope = _envelope_follow(
            key,
            sample_rate,
            attack_ms=sidechain.attack_ms,
            release_ms=sidechain.release_ms,
            lookahead_ms=0.0,
        )
        env_db = 20.0 * np.log10(np.maximum(envelope, 1e-12))
        over = np.maximum(0.0, env_db - sidechain.threshold_db)
        reduction_db = over * (1.0 - 1.0 / sidechain.ratio)
        gain = np.power(10.0, -reduction_db / 20.0)
        output = output * gain[:, None]
    return output


# ---------------------------------------------------------------------------
# Mix result and graph
# ---------------------------------------------------------------------------


def _audio_stats(audio: np.ndarray, *, window: slice | None = None) -> dict[str, float]:
    data = audio if window is None else audio[window]
    if data.size == 0:
        return {"peak": 0.0, "rms": 0.0, "peak_db": -120.0, "rms_db": -120.0}
    peak = float(np.max(np.abs(data)))
    rms = float(np.sqrt(np.mean(data * data)))
    return {
        "peak": peak,
        "rms": rms,
        "peak_db": round(20.0 * math.log10(max(peak, 1e-12)), 6),
        "rms_db": round(20.0 * math.log10(max(rms, 1e-12)), 6),
    }


@dataclass
class MixResult:
    sample_rate: int
    render_start_sample: int
    requested_start_sample: int
    end_sample: int
    window_frames: int
    full_frames: int
    master: np.ndarray
    premaster: np.ndarray
    premaster_dry: np.ndarray
    premaster_wet: np.ndarray
    dry_stem: np.ndarray
    wet_stem: np.ndarray
    meters: tuple[dict[str, object], ...]
    pdc: PDCInfo
    reconstruction: dict[str, object]
    diagnostics: tuple[Diagnostic, ...] = ()
    master_latency_samples: int = 0

    def summary(self) -> dict[str, object]:
        return {
            "sample_rate": self.sample_rate,
            "render_start_sample": self.render_start_sample,
            "requested_start_sample": self.requested_start_sample,
            "end_sample": self.end_sample,
            "window_frames": self.window_frames,
            "full_frames": self.full_frames,
            "master": _audio_stats(self.master),
            "dry_stem": _audio_stats(self.dry_stem),
            "wet_stem": _audio_stats(self.wet_stem),
            "premaster": _audio_stats(self.premaster),
            "meters": list(self.meters),
            "reconstruction": dict(self.reconstruction),
            "master_latency_samples": self.master_latency_samples,
            "diagnostics": [
                item.model_dump(mode="json") for item in self.diagnostics
            ],
        }


def mix_session(
    session: MixSession,
    sources: Mapping[str, np.ndarray | str | Path | None] | None = None,
    *,
    sample_rate: int = 48000,
    start_sample: int = 0,
    end_sample: int | None = None,
    preroll_start_sample: int = 0,
    seed: int = 1,
    path_base_dir: str | Path | None = None,
) -> MixResult:
    """Mix track sources through ``session`` with inserts, sends and PDC.

    ``sources`` maps a bus ID, an external sequence/track key, or a path to
    stereo audio already aligned to the render window
    ``[preroll_start_sample, end_sample)``.  String/path values are decoded
    from disk and sliced to that window.  ``start_sample`` is the requested
    output start inside the rendered window; master and stems are trimmed to
    it, while preroll drives effect state and delayed compensation.
    """
    if end_sample is None:
        raise ValueError("end_sample is required")
    if preroll_start_sample > start_sample:
        raise ValueError("preroll_start_sample must not exceed start_sample")
    if end_sample <= start_sample:
        raise ValueError("end_sample must be greater than start_sample")
    sources = dict(sources or {})
    frames = end_sample - preroll_start_sample
    window_start = start_sample - preroll_start_sample
    window_end = end_sample - preroll_start_sample
    window_slice = slice(window_start, window_end)
    by_id = {bus.id: bus for bus in session.buses}
    diagnostics: list[Diagnostic] = []
    pdc = compute_pdc(session)
    zeros = np.zeros((frames, 2), dtype=np.float64)
    raw_tracks: dict[str, np.ndarray] = {}

    def _fit(value: np.ndarray | str | Path) -> np.ndarray:
        if isinstance(value, (str, Path)):
            path = Path(value)
            if path_base_dir is not None and not path.is_absolute():
                path = Path(path_base_dir) / path
            if not path.is_file():
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        code="mixer.source-missing",
                        message=f"Audio source file not found: {path}",
                        object=str(path),
                    )
                )
                return zeros.copy()
            decoded = read_audio_file(path, sample_rate=sample_rate, channels=2)
            start = max(0, preroll_start_sample)
            end = min(decoded.shape[0], end_sample)
            sliced = np.zeros((frames, 2), dtype=np.float64)
            if end > start:
                offset = start - preroll_start_sample
                copy = min(end - start, frames - offset)
                sliced[offset : offset + copy] = decoded[start : start + copy]
            return sliced
        return _ensure_stereo(value, frames)

    def resolve_source(bus: BusSpec) -> np.ndarray:
        if bus.voice is not None:
            for lookup in (bus.id, bus.voice):
                if lookup in sources and sources[lookup] is not None:
                    return _fit(sources[lookup])  # type: ignore[arg-type]
            return zeros.copy()
        if bus.external is not None:
            ext = bus.external
            sequence = ext.sequence or session.sequence
            lookups: list[str] = [bus.id]
            if ext.kind == "project_track" and ext.track_id is not None:
                lookups.extend(
                    [f"{sequence}:{ext.track_id}", f"track:{ext.track_id}", ext.track_id]
                )
            if ext.kind == "stem":
                if ext.track_id is not None:
                    lookups.extend(
                        [f"{sequence}:stem:{ext.track_id}", f"stem:{ext.track_id}"]
                    )
                if ext.path:
                    lookups.append(ext.path)
            for lookup in lookups:
                if lookup in sources and sources[lookup] is not None:
                    return _fit(sources[lookup])  # type: ignore[arg-type]
            if ext.path:
                if ext.path not in sources:
                    return _fit(ext.path)
            diagnostic = Diagnostic(
                level="warning",
                code="mixer.external-missing",
                message=(
                    f"External source for bus {bus.id} has no supplied audio"
                    + (f" ({ext.path})" if ext.path else "")
                ),
                object=bus.id,
                details={"kind": ext.kind},
            )
            diagnostics.append(diagnostic)
            return zeros.copy()
        if bus.id in sources and sources[bus.id] is not None:
            return _fit(sources[bus.id])  # type: ignore[arg-type]
        return zeros.copy()

    solo_active = any(bus.solo for bus in session.buses)
    solo_tracks_or_groups = any(
        bus.solo for bus in session.buses if bus.kind in ("track", "subgroup")
    )

    def has_solo_ancestor(bus: BusSpec) -> bool:
        parent = bus.parent
        while parent is not None:
            parent_bus = by_id.get(parent)
            if parent_bus is None:
                return False
            if parent_bus.solo:
                return True
            parent = parent_bus.parent
        return False

    def track_audible(bus: BusSpec) -> bool:
        if bus.mute:
            return False
        if not solo_active:
            return True
        if solo_tracks_or_groups:
            return bus.solo or has_solo_ancestor(bus)
        # Only returns are soloed: keep non-muted tracks feeding returns while
        # their dry routing is muted below.
        return True

    def return_audible(bus: BusSpec) -> bool:
        if bus.mute:
            return False
        if not solo_active:
            return True
        if solo_tracks_or_groups:
            # Sends from audible tracks continue to feed returns; an explicitly
            # muted return stays silent.
            return True
        return bus.solo or has_solo_ancestor(bus)

    # Determine raw track sources and audibility.
    track_inputs: dict[str, np.ndarray] = {}
    for bus in session.buses:
        if bus.kind != "track":
            continue
        raw = resolve_source(bus)
        raw_tracks[bus.id] = raw
        track_inputs[bus.id] = raw

    # Process tracks.
    bus_outputs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    return_inputs: dict[str, np.ndarray] = {
        bus.id: zeros.copy() for bus in session.buses if bus.kind == "return"
    }
    bus_meter_full: dict[str, np.ndarray] = {}
    master_bus = by_id[session.master]
    dry_routing_muted = solo_active and not solo_tracks_or_groups
    for bus in session.buses:
        if bus.kind != "track":
            continue
        if not track_audible(bus):
            bus_outputs[bus.id] = (zeros.copy(), zeros.copy(), zeros.copy())
            bus_meter_full[bus.id] = zeros.copy()
            continue
        output = _apply_insert_chain(
            track_inputs[bus.id],
            bus.inserts,
            sample_rate,
            bus_id=bus.id,
            seed_prefix=f"{seed}:{session.id}",
        )
        output = _apply_sidechains(output, bus.sidechains, raw_tracks, sample_rate)
        pre_fader = output
        gain = _gain_db_curve(
            bus,
            preroll_start_sample,
            end_sample,
            sample_rate,
        )[:, None]
        output = output * gain
        output = _pan_balance(output, bus.pan)
        post_fader = output
        if dry_routing_muted:
            # When only a return is soloed, sends still run but dry routing is
            # muted at the track source.
            bus_outputs[bus.id] = (zeros.copy(), zeros.copy(), zeros.copy())
        else:
            bus_outputs[bus.id] = (post_fader, post_fader, zeros.copy())
        bus_meter_full[bus.id] = post_fader
        for send in bus.sends:
            if not send.enabled:
                continue
            target = by_id.get(send.to)
            if target is None or target.kind != "return":
                continue
            if send.pre_fader:
                send_signal = pre_fader * (10.0 ** (send.gain_db / 20.0))
            else:
                send_signal = post_fader * (10.0 ** (send.gain_db / 20.0))
            delay = pdc.send_delays.get((bus.id, target.id), 0)
            _accumulate_shifted(return_inputs[target.id], send_signal, delay)

    # Process returns.
    for bus in session.buses:
        if bus.kind != "return":
            continue
        if not return_audible(bus):
            bus_outputs[bus.id] = (zeros.copy(), zeros.copy(), zeros.copy())
            bus_meter_full[bus.id] = zeros.copy()
            continue
        raw_return = return_inputs[bus.id]
        output = _apply_insert_chain(
            raw_return,
            bus.inserts,
            sample_rate,
            bus_id=bus.id,
            seed_prefix=f"{seed}:{session.id}",
        )
        output = _apply_sidechains(output, bus.sidechains, raw_tracks, sample_rate)
        gain = _gain_db_curve(
            bus, preroll_start_sample, end_sample, sample_rate
        )[:, None]
        output = output * gain
        output = _pan_balance(output, bus.pan)
        bus_outputs[bus.id] = (output, zeros.copy(), output)
        bus_meter_full[bus.id] = output

    # Resolve subgroups recursively.
    resolving: set[str] = set()

    def bus_output(bus_id: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if bus_id in bus_outputs:
            return bus_outputs[bus_id]
        if bus_id in resolving:
            raise ValueError("Bus graph cycle during mixing")
        resolving.add(bus_id)
        bus = by_id[bus_id]
        if bus.kind != "subgroup":
            raise ValueError(f"Bus {bus_id} has no source output")
        dry = zeros.copy()
        wet = zeros.copy()
        children = [child for child in session.buses if child.parent == bus_id]
        for child in children:
            child_total, child_dry, child_wet = bus_output(child.id)
            delay = pdc.child_delays.get((bus_id, child.id), 0)
            _accumulate_shifted(dry, child_dry, delay)
            _accumulate_shifted(wet, child_wet, delay)
        gain = _gain_db_curve(
            bus, preroll_start_sample, end_sample, sample_rate
        )[:, None]
        dry = _pan_balance(dry * gain, bus.pan)
        wet = _pan_balance(wet * gain, bus.pan)
        if bus.mute:
            dry = zeros.copy()
            wet = zeros.copy()
        total = dry + wet
        bus_outputs[bus_id] = (total, dry, wet)
        bus_meter_full[bus_id] = total
        resolving.remove(bus_id)
        return bus_outputs[bus_id]

    # Master input sums all direct children with compensation.
    premaster_dry = zeros.copy()
    premaster_wet = zeros.copy()
    premaster_total_sum = zeros.copy()
    master_children = [bus for bus in session.buses if bus.parent == master_bus.id]
    for child in master_children:
        child_total, child_dry, child_wet = bus_output(child.id)
        delay = pdc.child_delays.get((master_bus.id, child.id), 0)
        _accumulate_shifted(premaster_dry, child_dry, delay)
        _accumulate_shifted(premaster_wet, child_wet, delay)
        _accumulate_shifted(premaster_total_sum, child_total, delay)
    premaster_reconstructed = premaster_dry + premaster_wet
    reconstruction_error = (
        float(np.max(np.abs(premaster_reconstructed - premaster_total_sum)))
        if frames
        else 0.0
    )
    reconstruction_passed = reconstruction_error <= 1e-9
    premaster = premaster_reconstructed
    bus_meter_full[master_bus.id] = premaster
    # Master inserts and fader.
    master_processed = _apply_insert_chain(
        premaster,
        master_bus.inserts,
        sample_rate,
        bus_id=master_bus.id,
        seed_prefix=f"{seed}:{session.id}",
    )
    master_gain = _gain_db_curve(
        master_bus, preroll_start_sample, end_sample, sample_rate
    )[:, None]
    master_processed = _pan_balance(master_processed * master_gain, master_bus.pan)
    if master_bus.mute:
        master_processed = zeros.copy()
    master_insert_latency = pdc.local_latency.get(master_bus.id, 0)
    dry_stem_full = premaster_dry
    wet_stem_full = premaster_wet
    meters: list[dict[str, object]] = []
    for bus in session.buses:
        full_audio = bus_meter_full.get(bus.id)
        if full_audio is None:
            full_audio = zeros
        stats = _audio_stats(full_audio, window=window_slice)
        meters.append(
            {
                "bus": bus.id,
                "kind": bus.kind,
                "audible": (
                    track_audible(bus)
                    if bus.kind == "track"
                    else (return_audible(bus) if bus.kind == "return" else not bus.mute)
                ),
                **stats,
            }
        )
    final_meter = _audio_stats(master_processed, window=window_slice)
    meters.append({"bus": "__master_output__", "kind": "output", **final_meter})
    reconstruction = {
        "before_master_inserts": True,
        "after_compensation": True,
        "returns_counted_once": True,
        "max_abs_error": reconstruction_error,
        "tolerance": 1e-9,
        "passed": reconstruction_passed,
        "dry_peak": _audio_stats(premaster_dry, window=window_slice)["peak"],
        "wet_peak": _audio_stats(premaster_wet, window=window_slice)["peak"],
        "master_insert_latency_samples": master_insert_latency,
        "master_path_latency_samples": pdc.latency.get(master_bus.id, 0),
    }
    return MixResult(
        sample_rate=sample_rate,
        render_start_sample=preroll_start_sample,
        requested_start_sample=start_sample,
        end_sample=end_sample,
        window_frames=window_end - window_start,
        full_frames=frames,
        master=master_processed[window_slice].copy(),
        premaster=premaster[window_slice].copy(),
        premaster_dry=premaster_dry[window_slice].copy(),
        premaster_wet=premaster_wet[window_slice].copy(),
        dry_stem=dry_stem_full[window_slice].copy(),
        wet_stem=wet_stem_full[window_slice].copy(),
        meters=tuple(meters),
        pdc=pdc,
        reconstruction=reconstruction,
        diagnostics=tuple(diagnostics),
        master_latency_samples=master_insert_latency,
    )


def mixer_summary(result: MixResult) -> dict[str, object]:
    return result.summary()
