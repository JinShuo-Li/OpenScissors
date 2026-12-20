import json
import shutil

import pytest

from openscissors.cli import main
from openscissors.scoring.models import Performance, Score
from openscissors.skills import get_skill


def test_palette_and_style(tmp_path, capsys):
    assert main(["scoring", "palette"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["styles"]) == 6 and len(data["effects"]) == 8
    assert len(data["voice_profiles"]) == 3
    for name in data["skills"]:
        assert get_skill(name)["kind"] == "task"
    target = tmp_path / "take"
    args = ["scoring", "style", "lofi", "--bars", "1", "--bpm", "120", "--out", str(target)]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["samples"] == 96000
    score = Score.model_validate_json((target / "score.json").read_bytes())
    assert (
        Performance.model_validate_json((target / "performance.json").read_bytes()).score_id
        == score.id
    )
    assert (target / "cue.mid").read_bytes().startswith(b"MThd")
    assert (target / "cue.wav").read_bytes().startswith(b"RIFF")
    assert (target / "midi-loss.json").exists()
    assert main(args) == 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Voice conditioning requires FFmpeg")
def test_sound_workflow(tmp_path, capsys):
    cue = tmp_path / "cue.wav"
    args = ["scoring", "sfx", "chime", "--seconds", "1", "--out", str(cue)]
    assert main(args) == 0
    assert main(args) == 1
    sheet = tmp_path / "lines.json"
    sheet.write_text(
        json.dumps(
            {"lines": [dict(speaker="A", text="你好", file="cue.wav", start=0, end=0.6)]}
        ),
        encoding="utf8",
    )
    folder = tmp_path / "mix"
    capsys.readouterr()
    assert main(["scoring", "dub", str(sheet), "--out", str(folder)]) == 0
    assert json.loads(capsys.readouterr().out)["rerecord_lines"] == [1]
    assert (
        main(["scoring", "voice", str(folder / "dub.wav"), "--out", str(tmp_path / "post.wav")])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["samples"] == 48000
