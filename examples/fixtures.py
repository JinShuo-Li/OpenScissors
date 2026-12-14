"""Generate reproducible mixed-rate sources with a moving chart and a sync cue."""

import argparse
import subprocess
from pathlib import Path


def generate(root: Path, seconds: int = 6, height: int = 360):
    root.mkdir(exist_ok=True, parents=True)
    for index, fps in enumerate(("30000/1001", "24", "60", "25")):
        width = height * 16 // 18 * 2
        video = (
            f"testsrc2=size={width}x{height}:rate={fps}:duration={seconds},hue=h={index * 72}"
        )
        audio = f"sine=f=440:r=48000:d={seconds},volume='if(between(t,1,1.15),5,0.2)':eval=frame,adelay={index * 80}:all=1"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-n",
                "-f",
                "lavfi",
                "-i",
                video,
                "-f",
                "lavfi",
                "-i",
                audio,
                "-t",
                str(seconds),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-c:a",
                "pcm_s16le",
                str(root / f"cam{index}.mkv"),
            ],
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--seconds", type=int, default=6)
    args = parser.parse_args()
    generate(args.root, args.seconds)
