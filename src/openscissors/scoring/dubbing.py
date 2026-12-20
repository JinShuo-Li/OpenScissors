"""Place local PCM takes at absolute sample offsets without cutting their tails."""

import json
import shutil
import wave
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from ..wav import WavFormatError, read_pcm_wav

RATE = 48_000


def _time(value: object) -> int:
    if type(value) not in (float, int) or not 0 <= value <= 3600:
        raise ValueError("Start and end must be finite seconds within one hour")
    return round(value * RATE)


def _stamp(frame: int) -> str:
    seconds, ms = divmod(round(frame / 48), 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02},{ms:03}"


def _take(root: Path, file: str, remaining: int) -> np.ndarray:
    path = (root / file).resolve()
    if Path(file).is_absolute() or not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Takes must be local files relative to the sheet directory")
    try:
        pcm = read_pcm_wav(path)
        channels = pcm.channels
        width = pcm.sample_width
        rate = pcm.sample_rate
        count = pcm.frames
        if channels not in (1, 2) or not 8000 <= rate <= RATE:
            raise ValueError("Expected mono or stereo PCM WAV at 8–48 kHz")
        samples = round(count * RATE / rate)
        if not 48 <= samples <= remaining:
            raise ValueError("Takes must last at least 1 ms and total at most 10 minutes")
        data = pcm.data
    except WavFormatError as exc:
        raise ValueError(f"Invalid PCM WAV: {file}") from exc
    if len(data) != count * width * channels:
        raise ValueError(f"Truncated PCM WAV: {file}")
    if width == 1:
        raw = np.frombuffer(data, np.uint8).astype(np.int32) - 128
    elif width == 3:
        octets = np.frombuffer(data, np.uint8).reshape(-1, 3).astype(np.int32)
        raw = ((octets @ [1, 256, 65536]) ^ 0x800000) - 0x800000
    else:
        raw = np.frombuffer(data, f"<i{width}")
    signal = raw.reshape(count, channels).astype(np.float32) / float(1 << (8 * width - 1))
    if rate != RATE:
        # Interpolate the original take on the delivery sample grid.
        source = np.arange(count)
        target = np.arange(samples) * (rate / RATE)
        signal = np.column_stack([np.interp(target, source, c) for c in signal.T]).astype("f")
    return signal  # Mono broadcasts to both channels during summation.


def assemble_dub(sheet: Path, out: Path) -> dict:
    """Write full-length aligned stems, a stereo mix, captions and pickup notes."""
    sheet, out = Path(sheet).resolve(), Path(out)
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    spec = json.loads(sheet.read_text(encoding="utf8"))
    lines = spec.get("lines") if isinstance(spec, dict) else None
    if not isinstance(lines, list) or not 1 <= len(lines) <= 1000:
        raise ValueError("Expected 1–1000 dubbing lines")
    takes, records, stems = [], [], {}
    remaining = RATE * 600
    total = 0
    for number, line in enumerate(lines, 1):
        if not isinstance(line, dict) or any(
            not isinstance(line.get(k), str) or not line[k].strip()
            for k in ("file", "speaker", "text")
        ):
            raise ValueError(f"Line {number} requires file, speaker and text")
        speaker = line["speaker"].strip()
        start, end = _time(line.get("start")), _time(line.get("end"))
        if end <= start:
            raise ValueError(f"Line {number} requires end after start")
        audio = _take(sheet.parent, line["file"], remaining)
        remaining -= len(audio)
        stop = start + len(audio)
        total = max(total, end, stop)
        stems.setdefault(speaker, f"speaker-{len(stems) + 1:02}.wav")
        if len(stems) > 32 or total * (len(stems) + 1) > 7200 * RATE:
            raise ValueError("Limit exceeded: 32 speakers or two hours of combined outputs")
        takes.append((speaker, start, stop, audio))
        records.append(
            dict(
                line=number,
                speaker=speaker,
                file=line["file"],
                text=" ".join(line["text"].split()),
                start=start / RATE,
                end=end / RATE,
                measured_end=stop / RATE,
                overrun=max(0, stop - end) / RATE,
            )
        )

    # Use the same gain in every file, including when overlapping speakers cancel.
    def blocks():
        for offset in range(0, total, RATE):
            length = min(RATE, total - offset)
            tracks = {name: np.zeros((length, 2), dtype="f") for name in stems}
            for name, start, stop, audio in takes:
                a, b = max(offset, start), min(offset + length, stop)
                if a < b:
                    tracks[name][a - offset : b - offset] += audio[a - start : b - start]
            yield {"dub.wav": sum(tracks.values()), **{stems[k]: v for k, v in tracks.items()}}

    peak = max(float(np.max(np.abs(track))) for block in blocks() for track in block.values())
    gain = 1 / max(1, peak)
    report = dict(
        sample_rate=RATE,
        channels=2,
        samples=total,
        gain=gain,
        stems=stems,
        lines=records,
        rerecord_lines=[r["line"] for r in records if r["overrun"]],
    )
    captions = []
    for i, row in enumerate(sorted(records, key=lambda r: r["start"]), 1):
        begin, finish = _time(row["start"]), round(row["measured_end"] * RATE)
        captions.append(f"{i}\n{_stamp(begin)} --> {_stamp(finish)}\n{row['text']}\n\n")

    out.mkdir(parents=True, exist_ok=False)
    try:
        with ExitStack() as stack:
            writers = {}
            for name in ("dub.wav", *stems.values()):
                writer = stack.enter_context(wave.open(str(out / name), "wb"))
                writer.setparams((2, 2, RATE, total, "NONE", "not compressed"))
                writers[name] = writer
            for block in blocks():
                for name, track in block.items():
                    writers[name].writeframesraw(
                        np.rint(track * gain * 32767).astype("<i2").tobytes()
                    )
        (out / "captions.srt").write_text("".join(captions), encoding="utf8")
        (out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
        )
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    return report
