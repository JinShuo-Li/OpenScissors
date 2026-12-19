"""Data-level low-latency audio worker protocol for render plans.

The worker serves fixed-size blocks from a :class:`RenderPlan`, rebuilding
held-note/pedal/tail-preroll state on seeks and rendering bounded chunks no
larger than its prebuffer plus lookahead.  It is a protocol-level reference
that can be driven by a real-time host loop without depending on a device API.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from .models import HeldNote, RenderPlan, SeekState, WorkerPlan
from .render import render_plan_audio, seek_state_at

__all__ = [
    "AudioWorker",
    "WorkerBlock",
    "WorkerMetrics",
    "run_worker_range",
    "worker_plan_summary",
]


@dataclass(frozen=True)
class WorkerBlock:
    """One block delivered by an :class:`AudioWorker`."""

    sequence: int
    start_sample: int
    end_sample: int
    audio: np.ndarray
    requested_start_sample: int
    preroll_start_sample: int
    held_notes: tuple[HeldNote, ...] = ()
    pedal_down: bool = False
    deterministic: bool = True
    nondeterministic: tuple[str, ...] = ()
    latency_samples: int = 0
    end_of_stream: bool = False
    peak: float = 0.0

    @property
    def frames(self) -> int:
        return int(self.audio.shape[0])

    @property
    def duration_seconds(self) -> Fraction:
        return Fraction(self.frames)

    def summary(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "start_sample": self.start_sample,
            "end_sample": self.end_sample,
            "frames": self.frames,
            "requested_start_sample": self.requested_start_sample,
            "preroll_start_sample": self.preroll_start_sample,
            "held_notes": [item.model_dump(mode="json") for item in self.held_notes],
            "pedal_down": self.pedal_down,
            "deterministic": self.deterministic,
            "nondeterministic": list(self.nondeterministic),
            "latency_samples": self.latency_samples,
            "end_of_stream": self.end_of_stream,
            "peak": self.peak,
        }


@dataclass
class WorkerMetrics:
    """Deterministic counters plus measured cold-load/render timings."""

    blocks_served: int = 0
    samples_served: int = 0
    chunks_rendered: int = 0
    seek_count: int = 0
    cold_load_ms: float = 0.0
    chunks_ms: float = 0.0
    serve_ms: float = 0.0
    first_block_ms: float = 0.0
    max_block_ms: float = 0.0
    max_chunk_ms: float = 0.0
    max_polyphony: int = 0
    synth_max_polyphony: int = 0
    planned_max_polyphony: int = 0
    frozen_blocks: int = 0
    deadline_misses: int = 0
    buffer_size: int = 128
    sample_rate: int = 48000
    lookahead_samples: int = 256
    prebuffer_samples: int = 512
    block_budget_ms: float = 0.0
    deterministic: bool = True
    nondeterministic: tuple[str, ...] = ()
    diagnostics: tuple[dict[str, object], ...] = ()
    _block_times_ms: list[float] = field(default_factory=list, repr=False)
    _chunk_times_ms: list[float] = field(default_factory=list, repr=False)

    @property
    def total_elapsed_ms(self) -> float:
        return self.chunks_ms + self.serve_ms

    @property
    def avg_block_ms(self) -> float:
        if not self._block_times_ms:
            return 0.0
        return sum(self._block_times_ms) / len(self._block_times_ms)

    @property
    def avg_chunk_ms(self) -> float:
        if not self._chunk_times_ms:
            return 0.0
        return sum(self._chunk_times_ms) / len(self._chunk_times_ms)

    @property
    def audio_ms(self) -> float:
        if self.sample_rate <= 0:
            return 0.0
        return self.samples_served / self.sample_rate * 1000.0

    @property
    def realtime_factor(self) -> float:
        elapsed = self.total_elapsed_ms
        if elapsed <= 0:
            return 0.0
        return self.audio_ms / elapsed

    def summary(self) -> dict[str, object]:
        return {
            "blocks_served": self.blocks_served,
            "samples_served": self.samples_served,
            "chunks_rendered": self.chunks_rendered,
            "seek_count": self.seek_count,
            "cold_load_ms": round(self.cold_load_ms, 3),
            "chunks_ms": round(self.chunks_ms, 3),
            "serve_ms": round(self.serve_ms, 3),
            "total_elapsed_ms": round(self.total_elapsed_ms, 3),
            "avg_block_ms": round(self.avg_block_ms, 4),
            "max_block_ms": round(self.max_block_ms, 4),
            "avg_chunk_ms": round(self.avg_chunk_ms, 4),
            "max_chunk_ms": round(self.max_chunk_ms, 4),
            "realtime_factor": round(self.realtime_factor, 4),
            "max_polyphony": self.max_polyphony,
            "synth_max_polyphony": self.synth_max_polyphony,
            "planned_max_polyphony": self.planned_max_polyphony,
            "frozen_blocks": self.frozen_blocks,
            "deadline_misses": self.deadline_misses,
            "block_budget_ms": round(self.block_budget_ms, 4),
            "buffer_size": self.buffer_size,
            "sample_rate": self.sample_rate,
            "lookahead_samples": self.lookahead_samples,
            "prebuffer_samples": self.prebuffer_samples,
            "deterministic": self.deterministic,
            "nondeterministic": list(self.nondeterministic),
            "diagnostics": list(self.diagnostics),
            "audio_ms": round(self.audio_ms, 4),
        }


def worker_plan_summary(plan: WorkerPlan | None) -> dict[str, object]:
    if plan is None:
        return {
            "protocol": "openscissors.scoring.audio-worker/1",
            "present": False,
            "deterministic": True,
            "nondeterministic": [],
        }
    return {
        "protocol": plan.protocol,
        "present": True,
        "sample_rate": plan.sample_rate,
        "buffer_size": plan.buffer_size,
        "lookahead_samples": plan.lookahead_samples,
        "prebuffer_samples": plan.prebuffer_samples,
        "seek_strategy": plan.seek_strategy,
        "range_behavior": plan.range_behavior,
        "deterministic": plan.deterministic,
        "nondeterministic": list(plan.nondeterministic),
        "max_polyphony": plan.max_polyphony,
        "instrument_engines": list(plan.instrument_engines),
    }


class AudioWorker:
    """Bounded-block renderer with seek-state reconstruction and tail preroll."""

    def __init__(
        self,
        plan: RenderPlan,
        *,
        frozen_audio: Mapping[str, np.ndarray | str | Path] | None = None,
        sources: Mapping[str, np.ndarray | str | Path] | None = None,
        seed: int = 1,
        block_size: int | None = None,
        lookahead_samples: int | None = None,
        prebuffer_samples: int | None = None,
        path_base_dir: str | Path | None = None,
        block_deadline_ms: float | None = None,
    ) -> None:
        self.plan = plan
        reference = plan.worker
        self.block_size = int(
            block_size
            if block_size is not None
            else (reference.buffer_size if reference is not None else 128)
        )
        if not 16 <= self.block_size <= 4096:
            raise ValueError("block_size must lie in 16..4096")
        planned_lookahead = (
            reference.lookahead_samples if reference is not None else self.block_size
        )
        self.lookahead_samples = int(
            lookahead_samples
            if lookahead_samples is not None
            else planned_lookahead
        )
        if self.lookahead_samples < 0:
            raise ValueError("lookahead_samples must not be negative")
        planned_prebuffer = (
            reference.prebuffer_samples if reference is not None else self.block_size * 8
        )
        self.prebuffer_samples = int(
            prebuffer_samples
            if prebuffer_samples is not None
            else max(planned_prebuffer, self.block_size * 2)
        )
        if self.prebuffer_samples <= 0:
            raise ValueError("prebuffer_samples must be positive")
        self.seed = int(seed)
        self.frozen_audio = frozen_audio or {}
        self.sources = sources or {}
        self.path_base_dir = path_base_dir
        self.frozen_blocks = 0
        self._stopped = False
        self._position = plan.start_sample
        self._buffer: np.ndarray | None = None
        self._buffer_start = 0
        self._buffer_end = 0
        self._pending_seek: SeekState | None = None
        self._current_seek = seek_state_at(plan, self._position)
        nondeterministic = tuple(plan.nondeterministic)
        self.deterministic = not nondeterministic
        if reference is not None and not reference.deterministic:
            self.deterministic = False
        default_budget = self.block_size / max(1, plan.sample_rate) * 1000.0
        self.block_deadline_ms = (
            float(block_deadline_ms)
            if block_deadline_ms is not None
            else default_budget * 4.0
        )
        self.metrics = WorkerMetrics(
            buffer_size=self.block_size,
            sample_rate=plan.sample_rate,
            lookahead_samples=self.lookahead_samples,
            prebuffer_samples=self.prebuffer_samples,
            block_budget_ms=default_budget,
            planned_max_polyphony=reference.max_polyphony if reference else 0,
            deterministic=self.deterministic,
            nondeterministic=nondeterministic,
        )
        self._chunk_frames = max(self.prebuffer_samples, self.block_size) + self.lookahead_samples
        self._diagnostic_keys: set[tuple[str, str]] = set()

    # -- introspection ---------------------------------------------------
    @property
    def position(self) -> int:
        return self._position

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def current_seek(self) -> SeekState:
        return self._current_seek

    @property
    def nondeterministic(self) -> tuple[str, ...]:
        return tuple(self.plan.nondeterministic)

    def _record_diagnostics(self, items: Sequence[Any]) -> None:
        collected = list(self.metrics.diagnostics)
        for item in items:
            if hasattr(item, "model_dump"):
                payload = item.model_dump(mode="json")
            else:
                payload = dict(item)
            key = (str(payload.get("code", "")), str(payload.get("object", "")))
            if key in self._diagnostic_keys:
                continue
            self._diagnostic_keys.add(key)
            collected.append(payload)
        self.metrics.diagnostics = tuple(collected)

    def seek(self, sample: int, *, preroll_samples: int | None = None) -> SeekState:
        """Move the playhead and rebuild held-note/pedal/tail state."""
        if self._stopped:
            raise RuntimeError("AudioWorker is stopped")
        if sample < 0 or sample > self.plan.cue_length_samples:
            raise ValueError("Seek sample is outside the planned cue")
        state = seek_state_at(
            self.plan, sample, preroll_samples=preroll_samples
        )
        self._position = sample
        self._pending_seek = state
        self._current_seek = state
        self._buffer = None
        self._buffer_start = sample
        self._buffer_end = sample
        self.metrics.seek_count += 1
        return state

    # -- rendering -------------------------------------------------------
    def _cue_limit(self) -> int:
        return self.plan.cue_length_samples

    def _prepare_chunk(self, start: int) -> float:
        limit = self._cue_limit()
        chunk_end = min(limit, start + self._chunk_frames)
        if chunk_end <= start:
            self._buffer = np.zeros((0, 2), dtype=np.float64)
            self._buffer_start = start
            self._buffer_end = start
            return 0.0
        state = self._current_seek if self._pending_seek is not None else seek_state_at(
            self.plan, start
        )
        if state.requested_start_sample != start:
            state = seek_state_at(self.plan, start)
        if self._pending_seek is not None:
            preroll_start = max(0, state.render_start_sample)
            self._pending_seek = None
        else:
            preroll_start = max(0, start - state.tail_samples)
        self._current_seek = state.model_copy(
            update={"render_start_sample": preroll_start}
        )
        window_plan = self.plan.model_copy(
            update={
                "start_sample": start,
                "end_sample": chunk_end,
                "preroll_start_sample": preroll_start,
                "seek": self._current_seek,
            }
        )
        began = time.perf_counter()
        result = render_plan_audio(
            window_plan,
            frozen_audio=self.frozen_audio,
            sources=self.sources,
            seed=self.seed,
            path_base_dir=self.path_base_dir,
        )
        elapsed_ms = (time.perf_counter() - began) * 1000.0
        frames = chunk_end - start
        audio = np.zeros((frames, 2), dtype=np.float64)
        copy = min(frames, result.master.shape[0])
        if copy > 0:
            audio[:copy] = result.master[:copy]
        self._buffer = audio
        self._buffer_start = start
        self._buffer_end = start + frames
        self.metrics.chunks_rendered += 1
        self.metrics.chunks_ms += elapsed_ms
        self._chunk_times_ms_append(elapsed_ms)
        self.metrics.max_chunk_ms = max(self.metrics.max_chunk_ms, elapsed_ms)
        if self.metrics.chunks_rendered == 1:
            self.metrics.cold_load_ms = elapsed_ms
            self.metrics.first_block_ms = elapsed_ms
        synth_poly = int(result.stats.get("max_polyphony", 0) or 0)
        self.metrics.synth_max_polyphony = max(
            self.metrics.synth_max_polyphony, synth_poly
        )
        self.metrics.max_polyphony = max(
            self.metrics.max_polyphony,
            synth_poly,
            self.metrics.planned_max_polyphony,
        )
        if result.frozen_used:
            self.frozen_blocks += 1
            self.metrics.frozen_blocks = self.frozen_blocks
        self._record_diagnostics(result.diagnostics)
        if not self.deterministic:
            self.metrics.deterministic = False
        return elapsed_ms

    def _chunk_times_ms_append(self, value: float) -> None:
        times = self.metrics._chunk_times_ms
        times.append(value)
        while len(times) > 4096:
            times.pop(0)

    def render_block(self, frames: int | None = None) -> WorkerBlock | None:
        """Render the next block starting at the current position.

        Returns ``None`` once the playhead reaches the end of the cue.
        """
        if self._stopped:
            raise RuntimeError("AudioWorker is stopped")
        count = self.block_size if frames is None else int(frames)
        if count <= 0:
            raise ValueError("Block frame count must be positive")
        if count > self.block_size:
            raise ValueError(
                f"Requested {count} frames exceeds worker block_size "
                f"{self.block_size}"
            )
        limit = self._cue_limit()
        if self._position >= limit:
            return None
        prepare_ms = 0.0
        if (
            self._buffer is None
            or self._position < self._buffer_start
            or self._position >= self._buffer_end
        ):
            prepare_ms = self._prepare_chunk(self._position)
        serve_started = time.perf_counter()
        assert self._buffer is not None
        available = self._buffer_end - self._position
        if available <= 0:
            return None
        n = min(count, available)
        start = self._position
        audio = self._buffer[
            start - self._buffer_start : start - self._buffer_start + n
        ].copy()
        self._position += n
        block_state = seek_state_at(self.plan, start)
        serve_elapsed = (time.perf_counter() - serve_started) * 1000.0
        block_elapsed = prepare_ms + serve_elapsed
        self.metrics.serve_ms += serve_elapsed
        self._block_times_ms_append(block_elapsed)
        self.metrics.max_block_ms = max(self.metrics.max_block_ms, block_elapsed)
        if (
            self.block_deadline_ms > 0
            and block_elapsed > self.block_deadline_ms
        ):
            self.metrics.deadline_misses += 1
        self.metrics.blocks_served += 1
        self.metrics.samples_served += n
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        return WorkerBlock(
            sequence=self.metrics.blocks_served,
            start_sample=start,
            end_sample=start + n,
            audio=audio,
            requested_start_sample=self.plan.start_sample,
            preroll_start_sample=block_state.render_start_sample,
            held_notes=block_state.held_notes,
            pedal_down=block_state.pedal_down,
            deterministic=self.deterministic,
            nondeterministic=self.nondeterministic,
            latency_samples=self.lookahead_samples,
            end_of_stream=self._position >= limit,
            peak=peak,
        )

    def _block_times_ms_append(self, value: float) -> None:
        times = self.metrics._block_times_ms
        times.append(value)
        while len(times) > 4096:
            times.pop(0)

    def render_range(
        self,
        start_sample: int,
        end_sample: int,
        *,
        block_size: int | None = None,
    ) -> list[WorkerBlock]:
        """Seek to ``start_sample`` and stream blocks through ``end_sample``."""
        if start_sample < 0 or end_sample > self.plan.cue_length_samples:
            raise ValueError("Render range lies outside the planned cue")
        if end_sample <= start_sample:
            raise ValueError("Render range end must be greater than start")
        size = int(block_size) if block_size is not None else self.block_size
        if size <= 0:
            raise ValueError("block_size must be positive")
        self.seek(start_sample)
        blocks: list[WorkerBlock] = []
        while self._position < end_sample:
            remaining = end_sample - self._position
            block = self.render_block(min(size, remaining))
            if block is None:
                break
            blocks.append(block)
        return blocks

    def stop(self) -> None:
        self._stopped = True
        self._buffer = None

    def summary(self) -> dict[str, object]:
        summary = self.metrics.summary()
        summary.update(
            {
                "plan_id": self.plan.id,
                "position": self._position,
                "stopped": self._stopped,
                "worker_plan": worker_plan_summary(self.plan.worker),
                "sequence": self.plan.sequence,
                "sample_rate": self.plan.sample_rate,
            }
        )
        return summary


def run_worker_range(
    plan: RenderPlan,
    start_sample: int = 0,
    end_sample: int | None = None,
    *,
    block_size: int | None = None,
    frozen_audio: Mapping[str, np.ndarray | str | Path] | None = None,
    sources: Mapping[str, np.ndarray | str | Path] | None = None,
    seed: int = 1,
    path_base_dir: str | Path | None = None,
    block_deadline_ms: float | None = None,
    lookahead_samples: int | None = None,
    prebuffer_samples: int | None = None,
) -> tuple[list[WorkerBlock], dict[str, object]]:
    """Convenience driver: stream a range and return blocks plus the summary."""
    end = plan.cue_length_samples if end_sample is None else int(end_sample)
    worker = AudioWorker(
        plan,
        frozen_audio=frozen_audio,
        sources=sources,
        seed=seed,
        block_size=block_size,
        lookahead_samples=lookahead_samples,
        prebuffer_samples=prebuffer_samples,
        path_base_dir=path_base_dir,
        block_deadline_ms=block_deadline_ms,
    )
    blocks = worker.render_range(start_sample, end, block_size=block_size)
    return blocks, worker.summary()
