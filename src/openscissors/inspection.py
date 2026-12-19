"""Optional inspection. A caller decides what to review and when."""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from .media import _run, render, resolve_nested
from .model import Project
from .plan import plan
from .sound import graph
from .timing import FrameRange

View = Literal["plan", "peek", "sheet", "scopes", "listen", "measure"]


def _audio(project, seq, root, window, out, solo, overwrite=False):
    project, seq = resolve_nested(project, seq, root)
    inputs = {}
    args = ["ffmpeg", "-nostdin", "-y" if overwrite else "-n", "-v", "error"]
    for t in seq.tracks:
        if t.kind != "audio" or t.muted:
            continue
        for c in t.clips:
            if c.enabled and c.span.start < window.end and c.asset not in inputs:
                inputs[c.asset] = len(inputs)
                args.extend(
                    ["-i", str((root / project.asset(c.asset).path).resolve(strict=True))]
                )
    args.extend(
        [
            "-filter_complex",
            graph(seq, inputs, window.start, window.end, solo),
            "-map",
            "[a]",
            "-ar",
            str(seq.sample_rate),
            "-c:a",
            "pcm_s24le",
            "-f",
            "wav",
            str(out),
        ]
    )
    _run(args)


def inspect(
    project: Project,
    root: Path,
    kind: View,
    output: Path | None = None,
    sequence: str = "main",
    window: FrameRange | None = None,
    solo: str | None = None,
    overwrite: bool = False,
):
    seq = project.sequence(sequence)
    resolved = plan(seq, window)
    window = resolved.window
    result = {
        "revision": project.revision,
        "window": window.model_dump(),
        "orphans": seq.orphans,
    }
    if kind == "plan":
        return dict(**result, plan=resolved.model_dump(mode="json"))
    if kind != "measure":
        if not output:
            raise ValueError("Provide an output path")
        if output.exists() and not overwrite:
            raise FileExistsError(output)
        if output.exists() and output.is_dir():
            raise IsADirectoryError(f"Output is a directory: {output}")
    with tempfile.TemporaryDirectory() as tmp:
        if kind in ("listen", "measure"):
            wav = Path(tmp) / "mix.wav" if kind == "measure" else output
            _audio(project, seq, root, window, wav, solo, overwrite)
            if kind == "measure":
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-i",
                        str(wav),
                        "-af",
                        "loudnorm=print_format=json",
                        "-f",
                        "null",
                        "-",
                    ],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode:
                    raise ValueError(proc.stderr[-1000:])
                values, _ = json.JSONDecoder().raw_decode(proc.stderr[proc.stderr.rfind("{") :])
                return dict(
                    **result,
                    lufs=values["input_i"],
                    true_peak_dbtp=values["input_tp"],
                    range_lu=values["input_lra"],
                )
        else:
            if kind not in ("sheet", "scopes", "peek"):
                raise ValueError("Unknown inspection")
            source = Path(tmp) / "review.mp4"
            if kind != "sheet":
                window = FrameRange(start=window.start, end=window.start + 1)
            render(project, sequence, source, root=root, window=window)
            args = [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y" if overwrite else "-n",
                "-i",
                str(source),
            ]
            if kind == "sheet":
                stride = max(1, (window.length + 11) // 12)
                args += [
                    "-vf",
                    f"select='not(mod(n,{stride}))',scale=320:-2,tile=4x3:padding=2",
                ]
                result["frames"] = list(range(window.start, window.end, stride))
            elif kind == "scopes":
                args += [
                    "-filter_complex",
                    "[0:v]split=3[a][b][c];[a]waveform,scale=480:320,setsar=1[x];[b]vectorscope,scale=320:320,setsar=1[y];[c]format=gbrp,waveform=m=column:c=7:d=parade,scale=480:320,setsar=1[z];[x][y][z]hstack=inputs=3",
                ]
            _run(
                [
                    *args,
                    "-frames:v",
                    "1",
                    "-c:v",
                    "png",
                    "-f",
                    "image2",
                    "-update",
                    "1",
                    str(output.resolve()),
                ]
            )
    return dict(**result, output=str(output))
