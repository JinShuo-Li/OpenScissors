"""Prepare a recorded take without changing its edit points or trimming breaths."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .audio_io import ffmpeg_executable

_RATE = 48000
_PEAK = -2.0
PROFILES = {
    "narration": dict(
        brief="Balanced documentary voice over a music bed.",
        target_lufs=-17,
        lra=9,
        highpass_hz=72,
        presence_db=1,
        deess=0.22,
        ratio=2.1,
    ),
    "lecture": dict(
        brief="Even level and clear consonants for long explanations.",
        target_lufs=-16,
        lra=7,
        highpass_hz=85,
        presence_db=1.6,
        deess=0.30,
        ratio=3,
    ),
    "intimate": dict(
        brief="Close microphone, quiet inflections and a wider dynamic range.",
        target_lufs=-20,
        lra=13,
        highpass_hz=58,
        presence_db=0,
        deess=0.15,
        ratio=1.45,
    ),
}


def _run(binary: str, *args: str) -> str:
    try:
        result = subprocess.run(
            [binary, "-nostdin", "-hide_banner", "-nostats", "-xerror", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Voice processing timed out") from exc
    if result.returncode:
        raise ValueError(f"Voice processing failed: {result.stderr[-1000:]}")
    return result.stderr


def _meter(log: str) -> dict:
    matches = re.findall(r'\{\s*"input_i"[^{}]+\}', log)
    if not matches:
        raise ValueError("FFmpeg returned no loudness measurement")
    return json.loads(matches[-1])


def _finite(value: str) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def _activity(log: str, seconds: float) -> list[list[float]]:
    """Return the complement of detected silence, in local stem seconds."""
    regions = []
    start = 0.0
    for event, raw in re.findall(r"silence_(start|end): ([0-9.eE+-]+)", log):
        at = min(seconds, max(0.0, float(raw)))
        if event == "start":
            if at > start:
                regions.append([start, at])
            start = seconds
        else:
            start = at
    if start < seconds:
        regions.append([start, seconds])
    return regions


def process_voice(
    source: Path, output: Path, profile: str = "narration", *, overwrite: bool = False
) -> dict:
    """Render a local recording to 48 kHz stereo PCM24 WAV using two-pass EBU R128.

    Meter values describe the conditioned input and the loudnorm output. Activity
    is a level-based hint for audio.duck. Offset it when placing the stem.
    """
    source, output = Path(source), Path(output)
    if profile not in PROFILES:
        raise ValueError(f"Unknown voice profile: {profile}")
    if not source.is_file():
        raise FileNotFoundError(source)
    if output.suffix.lower() != ".wav":
        raise ValueError("Voice output must have a .wav extension")
    if output.is_symlink() or (output.exists() and source.samefile(output)):
        raise ValueError("Choose a distinct, non-symlink output for the processed voice")
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    binary = ffmpeg_executable()
    if not binary:
        raise ValueError("FFmpeg is required to process a voice recording")
    spec = PROFILES[profile]
    filters = (
        f"aresample={_RATE},aformat=sample_rates={_RATE}:channel_layouts=stereo,"
        f"highpass=f={spec['highpass_hz']},"
        f"equalizer=f=2700:t=q:w=1:g={spec['presence_db']},"
        f"deesser=i={spec['deess']},"
        f"acompressor=threshold=0.125:ratio={spec['ratio']}:attack=12:release=160"
    )
    meter = f"loudnorm=I={spec['target_lufs']}:LRA={spec['lra']}:TP={_PEAK}:print_format=json"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        raw, staged = (
            Path(work).resolve() / "conditioned.f32",
            Path(work).resolve() / "take.wav",
        )
        # Keep the exact decoded length and use the same conditioned samples for both passes.
        first = _meter(
            _run(
                binary,
                "-protocol_whitelist",
                "file",
                "-i",
                str(source.resolve()),
                "-filter_complex",
                f"[0:a:0]{filters},asplit[raw][m];[raw]aresample={_RATE}[bed];[m]{meter},anullsink",
                "-map",
                "[bed]",
                "-f",
                "f32le",
                str(raw),
            )
        )
        samples = raw.stat().st_size // 8
        if not samples:
            raise ValueError("Voice recording is empty")
        seconds = samples / _RATE
        warnings = []
        level, peak = _finite(first["input_i"]), _finite(first["input_tp"])
        if level is None or peak is None:
            # Silence and sub-400 ms material can fall outside the integrated gate.
            # Preserve quiet takes rather than amplifying noise or feeding infinity to FFmpeg.
            gain = min(0, _PEAK - peak) if peak is not None else 0
            normalize = f"volume={gain}dB"
            warnings.append(
                "Unmeasurable loudness: normalization bypassed, peak attenuation only."
            )
        else:
            normalize = (
                f"{meter}:linear=true:measured_I={level}:measured_TP={peak}:"
                f"measured_LRA={first['input_lra']}:measured_thresh={first['input_thresh']}:"
                f"offset={first['target_offset']}"
            )
        log = _run(
            binary,
            "-f",
            "f32le",
            "-ar",
            str(_RATE),
            "-ac",
            "2",
            "-i",
            str(raw),
            "-af",
            f"{normalize},aresample={_RATE},apad=whole_len={samples},"
            f"atrim=end_sample={samples},silencedetect=n=-42dB:d=0.18",
            "-c:a",
            "pcm_s24le",
            str(staged),
        )
        measured = _meter(log) if not warnings else None
        regions = _activity(log, seconds) if peak is not None else []
        report = dict(
            profile=profile,
            output=str(output),
            sample_rate=_RATE,
            channels=2,
            samples=samples,
            seconds=seconds,
            target_lufs=spec["target_lufs"],
            input_lufs=level,
            output_lufs=_finite(measured["output_i"]) if measured else None,
            true_peak_dbtp=_finite(measured["output_tp"]) if measured else None,
            normalization=measured["normalization_type"] if measured else "bypassed",
            speech_seconds=regions,
            warnings=warnings,
        )
        if overwrite:
            os.replace(staged, output)
        else:
            os.link(staged, output)
    return report
