import shutil
import struct
import subprocess

import pytest

from openscissors.ffmpeg_support import filter_complex_file_args
from openscissors.wav import WavFormatError, read_pcm_wav


def _wav_bytes(channels, width, rate, data, *, extensible=False):
    block = channels * width
    if extensible:
        fmt = struct.pack("<HHIIHH", 0xFFFE, channels, rate, rate * block, block, width * 8)
        fmt += struct.pack("<HHI", 22, width * 8, 3)
        fmt += bytes.fromhex("0100000000001000800000aa00389b71")
    else:
        fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * block, block, width * 8)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def test_read_pcm_wav_reads_plain_and_extensible_headers(tmp_path):
    stereo = bytes(range(24))
    extensible = tmp_path / "extensible.wav"
    extensible.write_bytes(_wav_bytes(2, 3, 48000, stereo, extensible=True))
    pcm = read_pcm_wav(extensible)
    assert (pcm.channels, pcm.sample_width, pcm.sample_rate, pcm.frames) == (2, 3, 48000, 4)
    assert pcm.data == stereo

    plain = tmp_path / "plain.wav"
    plain.write_bytes(_wav_bytes(1, 2, 44100, b"\x01\x00\x02\x00"))
    pcm = read_pcm_wav(plain)
    assert (pcm.channels, pcm.sample_width, pcm.sample_rate, pcm.frames) == (1, 2, 44100, 2)
    assert pcm.data == b"\x01\x00\x02\x00"


def test_read_pcm_wav_preserves_declared_frames_and_rejects_other_formats(tmp_path):
    payload = b"\x00" * 24
    raw = _wav_bytes(2, 3, 48000, payload, extensible=True)
    truncated = tmp_path / "truncated.wav"
    truncated.write_bytes(raw[:-6])
    pcm = read_pcm_wav(truncated)
    assert pcm.frames == 4 and len(pcm.data) == 18

    bad = tmp_path / "float.wav"
    fmt = struct.pack("<HHIIHH", 3, 1, 48000, 192000, 4, 32)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", 4) + b"\x00" * 4
    bad.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    with pytest.raises(WavFormatError):
        read_pcm_wav(bad)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_filter_complex_file_args_runs_with_installed_ffmpeg(tmp_path):
    script = tmp_path / "filters.txt"
    script.write_text("[0:v]null[v]", encoding="utf8")
    args = filter_complex_file_args(script)
    assert args[1] == str(script)
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=2x2:r=1:d=1",
            *args,
            "-map",
            "[v]",
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_filter_complex_file_args_falls_back_when_ffmpeg_is_missing(tmp_path):
    script = tmp_path / "filters.txt"
    assert filter_complex_file_args(script, str(tmp_path / "missing-ffmpeg")) == [
        "-filter_complex_script",
        str(script),
    ]
