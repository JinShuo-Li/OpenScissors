"""Measure the compositor and the entire render path on a local CPU."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter

import cv2
import numpy as np

from openscissors import Project, Sequence
from openscissors.composite import layer
from openscissors.effects import Picture
from openscissors.media import probe, render


def measure(call, repeats):
    call()
    samples = []
    for _ in range(repeats):
        start = perf_counter()
        call()
        samples.append((perf_counter() - start) * 1000)
    return round(median(samples), 3)


def run(folder, export):
    cv2.setNumThreads(1)
    src = np.random.default_rng(22).integers(0, 256, (1080, 1920, 3), dtype=np.uint8)
    base = src[::-1].copy()
    controls = {
        "inset": Picture(x=0.75, y=0.75, scale=0.25),
        "grade": Picture(grade=dict(exposure=0.3, temperature=0.1, saturation=0.8)),
        "opacity": Picture(opacity=0.5),
    }
    for name, picture in controls.items():
        print(
            json.dumps(
                {
                    "case": name,
                    "ms": measure(lambda p=picture: layer(base, src, p, 0, folder), 30),
                }
            ),
            flush=True,
        )
    if not export:
        return
    path = folder / "source.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=30:d=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(path),
        ],
        check=True,
    )
    clip = dict(asset="a", span=dict(start=0, end=60))
    seq = Sequence(
        id="main",
        width=1280,
        height=720,
        tracks=[
            dict(id="base", kind="video", clips=[dict(id="main", **clip)]),
            dict(
                id="inset",
                kind="video",
                clips=[dict(id="pip", picture=controls["inset"], **clip)],
            ),
        ],
    )
    project = Project(assets=[probe("a", path)], sequences=[seq])
    out = folder / "result.mp4"

    def encode():
        render(project, "main", out)
        out.unlink()

    print(json.dumps({"case": "720p export", "ms": measure(encode, 3)}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as dirname:
        run(Path(dirname), args.export)
