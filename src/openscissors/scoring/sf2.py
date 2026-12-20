"""Original self-authored SoundFont 2 fixture generation for R6 verification.

The generated bank uses only additive waveforms computed in this module.  It
contains no third-party samples or presets and exists so FluidSynth and
adapter tests can exercise a real SoundFont path without redistributing
licensed acoustic banks.  It is a protocol and workflow fixture, not a claim
about acoustic sample quality.
"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import Field

from ..timing import Record

__all__ = [
    "DEFAULT_ORIGINAL_PRESETS",
    "SoundFontInfo",
    "SoundFontPreset",
    "original_bank_info",
    "write_original_soundfont",
]

Waveform = Literal["piano", "harp", "violin", "strings", "tone"]


class SoundFontPreset(Record):
    program: int = Field(ge=0, le=127)
    bank: int = Field(default=0, ge=0, le=127)
    name: str = Field(default="", max_length=20)
    waveform: Waveform = "tone"
    root_key: int = Field(default=60, ge=0, le=127)
    seconds: float = Field(default=0.8, gt=0.05, le=8.0)


class SoundFontInfo(Record):
    format: Literal["openscissors.scoring.sf2_fixture/1"] = (
        "openscissors.scoring.sf2_fixture/1"
    )
    path: str
    checksum: str
    bytes: int = Field(ge=0)
    sample_rate: int = Field(ge=8000)
    presets: tuple[SoundFontPreset, ...] = ()
    license: str = (
        "original self-authored synthetic SoundFont fixture; no third-party samples"
    )


DEFAULT_ORIGINAL_PRESETS: tuple[SoundFontPreset, ...] = (
    SoundFontPreset(program=0, name="OS Piano", waveform="piano"),
    SoundFontPreset(program=40, name="OS Violin", waveform="violin"),
    SoundFontPreset(program=46, name="OS Harp", waveform="harp"),
    SoundFontPreset(program=48, name="OS Strings", waveform="strings"),
)


def _chunk(chunk_id: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if len(payload) % 2 else b""
    return chunk_id + struct.pack("<I", len(payload)) + payload + pad


def _name20(name: str) -> bytes:
    return name.encode("utf8", errors="replace")[:20].ljust(20, b"\x00")


def _generator(operator: int, amount: int | tuple[int, int]) -> bytes:
    if isinstance(amount, tuple):
        payload = bytes((max(0, min(127, amount[0])), max(0, min(127, amount[1]))))
    else:
        payload = struct.pack("<h", max(-32768, min(32767, int(amount))))
    return struct.pack("<H", operator) + payload


def _root_hz(root_key: int) -> float:
    return 440.0 * 2.0 ** ((root_key - 69) / 12.0)


def _envelope(count: int, sample_rate: int, attack: float, release: float) -> np.ndarray:
    if count <= 0:
        return np.zeros(0, dtype=np.float64)
    env = np.ones(count, dtype=np.float64)
    attack_samples = min(count, max(1, int(sample_rate * attack)))
    attack_curve = np.linspace(0.0, 1.0, attack_samples, endpoint=False)
    env[:attack_samples] = np.sin(attack_curve * math.pi / 2.0) ** 2
    release_samples = min(count, max(1, int(sample_rate * release)))
    release_curve = np.linspace(1.0, 0.0, release_samples, endpoint=False)
    env[-release_samples:] *= np.sin(release_curve * math.pi / 2.0) ** 2
    return env


def _render_waveform(
    preset: SoundFontPreset, sample_rate: int
) -> np.ndarray:
    count = int(round(sample_rate * preset.seconds))
    t = np.arange(count, dtype=np.float64) / sample_rate
    base = _root_hz(preset.root_key)
    if preset.waveform == "piano":
        partials = (1.0, 0.46, 0.27, 0.16, 0.10, 0.06, 0.04, 0.025)
        signal = np.zeros(count, dtype=np.float64)
        for index, amplitude in enumerate(partials, start=1):
            inharmonic = base * index * math.sqrt(1.0 + 0.00012 * index * index)
            decay = np.exp(-t * (1.6 + 0.55 * index))
            signal += amplitude * decay * np.sin(2 * math.pi * inharmonic * t)
        signal *= _envelope(count, sample_rate, 0.003, 0.04)
    elif preset.waveform == "harp":
        partials = (1.0, 0.52, 0.30, 0.14, 0.07, 0.035)
        signal = np.zeros(count, dtype=np.float64)
        for index, amplitude in enumerate(partials, start=1):
            decay = np.exp(-t * (2.1 + 1.25 * index))
            signal += amplitude * decay * np.sin(2 * math.pi * base * index * t)
        signal *= _envelope(count, sample_rate, 0.002, 0.06)
    elif preset.waveform == "violin":
        partials = tuple(1.0 / index for index in range(1, 11))
        phase = 2 * math.pi * base * t
        vibrato_phase = (
            2 * math.pi * 5.5 * np.clip(t - 0.12, 0.0, None)
        )
        vibrato = 0.0045 * np.sin(vibrato_phase)
        signal = np.zeros(count, dtype=np.float64)
        for index, amplitude in enumerate(partials, start=1):
            signal += amplitude * np.sin(index * (phase + vibrato * base))
        bow = _envelope(count, sample_rate, 0.035, 0.05)
        noise = 0.012 * np.sin(2 * math.pi * 2.0 * t) * np.sin(phase * 0.5)
        signal = (0.7 * signal + noise) * bow
    elif preset.waveform == "strings":
        detunes = (-0.0035, 0.0, 0.0035)
        partials = tuple(1.0 / index for index in range(1, 9))
        signal = np.zeros(count, dtype=np.float64)
        for offset, detune in enumerate(detunes):
            pitch = base * (1.0 + detune)
            phase = 2 * math.pi * pitch * t + offset * 0.7
            for index, amplitude in enumerate(partials, start=1):
                signal += (amplitude / len(detunes)) * np.sin(index * phase)
        signal *= _envelope(count, sample_rate, 0.065, 0.06)
    else:
        signal = np.sin(2 * math.pi * base * t)
        signal *= _envelope(count, sample_rate, 0.005, 0.03)
    peak = float(np.max(np.abs(signal))) if signal.size else 0.0
    if peak > 0:
        signal = signal * (0.62 / peak)
    quantized = np.clip(np.round(signal * 32767.0), -32768, 32767).astype("<i2")
    return quantized


def _build_soundfont(presets: Sequence[SoundFontPreset], sample_rate: int, bank_name: str) -> bytes:
    samples = bytearray()
    frame_cursor = 0
    headers: list[tuple[int, int, int, int]] = []
    for preset in presets:
        pcm = _render_waveform(preset, sample_rate)
        frames = int(pcm.shape[0])
        start = frame_cursor
        end = start + frames - 1
        headers.append((start, end, preset.root_key, preset.seconds > 0))
        samples += pcm.astype("<i2").tobytes()
        # SoundFont convention appends 46 silent frames after sample data.
        samples += b"\x00" * (46 * 2)
        frame_cursor = start + frames + 46

    info = (
        _chunk(b"ifil", struct.pack("<HH", 2, 1))
        + _chunk(b"isng", b"EMU8000\x00")
        + _chunk(b"INAM", bank_name.encode("utf8")[:256].ljust(256, b"\x00"))
    )
    sdta = _chunk(b"smpl", bytes(samples))

    preset_names = [
        (preset.name or f"OS Preset {index + 1}") for index, preset in enumerate(presets)
    ]
    phdr = bytearray()
    for index, preset in enumerate(presets):
        phdr += _name20(preset_names[index])
        phdr += struct.pack(
            "<HHHIII", preset.program, preset.bank, index, 0, 0, 0
        )
    phdr += _name20("EOP") + struct.pack("<HHHIII", 0, 0, len(presets), 0, 0, 0)

    pbag = bytearray()
    for index in range(len(presets)):
        pbag += struct.pack("<HH", index, 0)
    pbag += struct.pack("<HH", len(presets), 0)

    pmod = b"\x00" * 10
    pgen = bytearray()
    for index in range(len(presets)):
        pgen += _generator(41, index)
    pgen += struct.pack("<HH", 0, 0)

    inst = bytearray()
    for index in range(len(presets)):
        inst += _name20(f"{bank_name[:10]} I{index + 1}")
        inst += struct.pack("<H", index)
    inst += _name20("EOI") + struct.pack("<H", len(presets))

    ibag = bytearray()
    for index in range(len(presets)):
        ibag += struct.pack("<HH", index * 3, 0)
    ibag += struct.pack("<HH", len(presets) * 3, 0)

    imod = b"\x00" * 10
    igen = bytearray()
    for index in range(len(presets)):
        igen += _generator(43, (0, 127))
        # FluidSynth validates trailing sampleID placement and first keyRange.
        igen += _generator(54, 0)
        igen += _generator(53, index)
    igen += struct.pack("<HH", 0, 0)

    shdr = bytearray()
    for index, _preset in enumerate(presets):
        start, end, root, _ = headers[index]
        shdr += _name20(f"{preset_names[index]} S{index + 1}")
        shdr += struct.pack(
            "<IIIIIBbHH",
            start,
            end,
            start,
            end,
            sample_rate,
            root,
            0,
            0,
            1,
        )
    shdr += _name20("EOS") + b"\x00" * 26

    pdta = (
        _chunk(b"phdr", bytes(phdr))
        + _chunk(b"pbag", bytes(pbag))
        + _chunk(b"pmod", pmod)
        + _chunk(b"pgen", bytes(pgen))
        + _chunk(b"inst", bytes(inst))
        + _chunk(b"ibag", bytes(ibag))
        + _chunk(b"imod", imod)
        + _chunk(b"igen", bytes(igen))
        + _chunk(b"shdr", bytes(shdr))
    )
    body = (
        b"sfbk"
        + _chunk(b"LIST", b"INFO" + info)
        + _chunk(b"LIST", b"sdta" + sdta)
        + _chunk(b"LIST", b"pdta" + pdta)
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def original_bank_info(
    path: str | Path,
    presets: Sequence[SoundFontPreset] | None = None,
    *,
    sample_rate: int = 44100,
) -> SoundFontInfo:
    target = Path(path)
    data = target.read_bytes()
    return SoundFontInfo(
        path=str(target),
        checksum=hashlib.sha256(data).hexdigest(),
        bytes=len(data),
        sample_rate=sample_rate,
        presets=tuple(presets or DEFAULT_ORIGINAL_PRESETS),
    )


def write_original_soundfont(
    path: str | Path,
    *,
    presets: Sequence[SoundFontPreset] | None = None,
    sample_rate: int = 44100,
    bank_name: str = "OpenScissors Original Fixture",
) -> SoundFontInfo:
    """Write an original multi-preset SoundFont 2 file and return its identity."""
    if not 8000 <= sample_rate <= 192000:
        raise ValueError("SoundFont fixture sample rate must lie in 8000..192000")
    chosen_presets = tuple(presets) if presets is not None else DEFAULT_ORIGINAL_PRESETS
    if not chosen_presets:
        raise ValueError("At least one SoundFont preset is required")
    programs = [(preset.bank, preset.program) for preset in chosen_presets]
    if len(set(programs)) != len(programs):
        raise ValueError("SoundFont fixture presets must have unique bank/program pairs")
    target = Path(path)
    data = _build_soundfont(chosen_presets, sample_rate, bank_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return SoundFontInfo(
        path=str(target),
        checksum=hashlib.sha256(data).hexdigest(),
        bytes=len(data),
        sample_rate=sample_rate,
        presets=chosen_presets,
    )
