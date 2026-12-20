"""FFmpeg command-line compatibility helpers."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from functools import cache
from pathlib import Path


@cache
def _probe_filter_complex_option(binary: str) -> str:
    with tempfile.TemporaryDirectory(prefix="openscissors-ffmpeg-probe-") as directory:
        script = Path(directory) / "filters.txt"
        script.write_text("[0:v]null[v]", encoding="utf8")
        command = [
            binary,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=2x2:r=1:d=1",
            "-/filter_complex",
            str(script),
            "-map",
            "[v]",
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ]
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "-filter_complex_script"
    if result.returncode == 0:
        return "-/filter_complex"
    return "-filter_complex_script"


def filter_complex_file_args(script: Path | str, ffmpeg: str = "ffmpeg") -> list[str]:
    """Load a complex filtergraph from a file on old and new FFmpeg builds.

    FFmpeg 9 removed the legacy ``-filter_complex_script`` option in favor of
    the generic ``-/filter_complex`` file loader. Probe the executable once and
    cache the result so both old and new builds receive a supported option.
    """
    binary = shutil.which(ffmpeg) or ffmpeg
    return [_probe_filter_complex_option(binary), str(script)]
