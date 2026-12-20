import hashlib
import json
import shutil
import subprocess
import wave
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from openscissors import (
    Asset,
    Clip,
    FrameRange,
    Observation,
    Project,
    Sequence,
    Track,
)
from openscissors.captions import Cue, Style
from openscissors.effects import Card, CardText, Picture
from openscissors.media import probe
from openscissors.model import Marker, ProtectedRange
from openscissors.moments import (
    audio_excerpt,
    classify_region,
    contact_sheet,
    cut_neighborhood,
    map_source_range,
    select,
    timeline_to_source,
)

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg tools required",
)

FPS = 30
WIDTH = 160
HEIGHT = 90


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp("editorial-moments")
    path = root / "aerial.mp4"
    subprocess.check_call(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={WIDTH}x{HEIGHT}:rate={FPS}:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )
    return root


def _project(root: Path) -> tuple[Project, Asset]:
    aerial = probe("aerial", root / "aerial.mp4").model_copy(
        update={"path": "aerial.mp4"}
    )
    card = Asset(
        id="title-card",
        kind="card",
        card=Card(
            box=(0.55, 0.45, 0.4, 0.25),
            fill="#000000AA",
            padding=0.02,
            lines=(CardText(text="OpenScissors Title", size=0.08, color="#FFFFFF"),),
        ),
    )
    sequence = Sequence(
        id="main",
        width=WIDTH,
        height=HEIGHT,
        fps=FPS,
        sample_rate=48000,
        styles=(Style(name="Base", font="DejaVu Sans", size=8, margin=6),),
        cues=(
            Cue(
                id="cue-open",
                span=dict(start=0, end=20),
                text="Hello watermark",
                style="Base",
            ),
        ),
        markers=(Marker(id="beat-1", at=10, kind="beat", text="Beat one"),),
        protected=(ProtectedRange(id="keep", span=FrameRange(start=40, end=50), label="Keep"),),
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="c1",
                        asset="aerial",
                        span=FrameRange(start=0, end=25),
                        source_in=Fraction(0),
                        picture=Picture(),
                    ),
                    Clip(
                        id="c2",
                        asset="aerial",
                        span=FrameRange(start=30, end=60),
                        source_in=Fraction(0),
                        picture=Picture(),
                    ),
                ),
            ),
            Track(
                id="V2",
                kind="video",
                clips=(
                    Clip(
                        id="rev",
                        asset="aerial",
                        span=FrameRange(start=0, end=20),
                        source_in=Fraction(1),
                        rate=Fraction(-1),
                        picture=Picture(),
                    ),
                ),
            ),
            Track(
                id="V3",
                kind="video",
                clips=(
                    Clip(
                        id="pre",
                        asset="aerial",
                        span=FrameRange(start=0, end=30),
                        source_in=Fraction(0),
                        picture=Picture(),
                    ),
                    Clip(
                        id="fast",
                        asset="aerial",
                        span=FrameRange(start=30, end=45),
                        source_in=Fraction(0),
                        rate=Fraction(2),
                        picture=Picture(),
                    ),
                ),
            ),
            Track(
                id="Titles",
                kind="video",
                clips=(
                    Clip(
                        id="title",
                        asset="title-card",
                        span=FrameRange(start=0, end=30),
                        picture=Picture(x=0.75, y=0.55, scale=1.0),
                    ),
                ),
            ),
            Track(
                id="A1",
                kind="audio",
                clips=(
                    Clip(
                        id="score",
                        asset="aerial",
                        span=FrameRange(start=0, end=60),
                    ),
                ),
            ),
        ),
    )
    project = Project(
        assets=(aerial, card),
        sequences=(sequence,),
        observations=(
            Observation(
                id="obs-ok",
                kind="word",
                asset="aerial",
                start=Fraction(1, 10),
                end=Fraction(4, 10),
                text="Computer",
                fingerprint=aerial.info.fingerprint,
            ),
            Observation(
                id="obs-stale",
                kind="word",
                asset="aerial",
                start=Fraction(1, 2),
                end=Fraction(7, 10),
                text="Stale phrase",
                fingerprint="previous-fingerprint",
            ),
        ),
    )
    return project, aerial


def test_contact_sheet_audio_and_source_occurrences(media):
    project, _ = _project(media)
    sheet = contact_sheet(
        project,
        media,
        media / "sheet.png",
        window={"start": 0, "end": 30},
        frames=[0, 15, 29],
        columns=2,
        tile_width=160,
    )
    assert sheet["kind"] == "contact_sheet"
    assert len(sheet["frames"]) == 3
    assert (sheet["columns"], sheet["rows"]) == (2, 2)
    with Image.open(sheet["output"]) as image:
        assert image.size == (sheet["width"], sheet["height"])
        assert image.format == "PNG"
    assert sheet["sha256"] == hashlib.sha256(Path(sheet["output"]).read_bytes()).hexdigest()
    first = sheet["frames"][0]
    assert first["timecode"].startswith("00:00:00")
    assert {clip["clip"] for clip in first["clips"]} >= {"c1", "rev", "pre", "title"}
    assert "frame 0" in first["label"]
    assert sheet["hints"][0]["action"] == "inspect"
    with pytest.raises(FileExistsError):
        contact_sheet(
            project,
            media,
            media / "sheet.png",
            window={"start": 0, "end": 30},
            frames=[0],
        )

    excerpt = audio_excerpt(
        project, media, media / "excerpt.wav", window={"start": 0, "end": 30}, solo="A1"
    )
    assert excerpt["kind"] == "audio_excerpt"
    assert excerpt["samples"] == {"start": 0, "end": 48000, "count": 48000}
    assert excerpt["audio"]["channels"] == 2
    assert excerpt["audio"]["sample_rate"] == 48000
    assert excerpt["audio"]["sample_width_bytes"] == 3
    assert excerpt["audio"]["frames"] == 48000
    assert excerpt["audio"]["peak"] > 0 and excerpt["audio"]["silent"] is False
    assert [clip["clip"] for clip in excerpt["clips"]] == ["score"]
    with wave.open(str(media / "excerpt.wav"), "rb") as handle:
        assert handle.getframerate() == 48000 and handle.getnchannels() == 2
    with pytest.raises(ValueError):
        audio_excerpt(
            project, media, media / "bad.wav", window={"start": 0, "end": 30}, solo="Titles"
        )

    mapped = map_source_range(project, start=Fraction(1, 2), end=Fraction(4, 5), asset="aerial")
    rows = {row["clip"]: row for row in mapped["occurrences"]}
    assert {"c1", "c2", "rev", "fast", "pre", "score"} <= set(rows)
    assert rows["c1"]["occurrence"] != rows["c2"]["occurrence"]
    assert rows["c1"]["id"].startswith("occurrence:main:V1:c1:")
    assert rows["rev"]["reversed"] is True
    assert rows["fast"]["rate"] == "2" and rows["fast"]["hold"] is False
    assert rows["fast"]["source"]["start"] == "1/2"
    assert rows["c1"]["source"]["start"] == "1/2" and rows["c2"]["source"]["start"] == "1/2"
    assert rows["rev"]["source"]["end"] == "4/5"
    assert mapped["ambiguous"] is True and mapped["count"] == len(mapped["occurrences"])
    assert map_source_range(project, start="1/2", end="4/5", asset="aerial") == mapped

    direct = timeline_to_source(project, frame=32)
    by_clip = {row["clip"]: row for row in direct["rows"]}
    assert by_clip["c2"]["source"]["time"] == str(Fraction(2, 30))
    assert by_clip["fast"]["source"]["time"] == str(Fraction(4, 30))
    assert by_clip["fast"]["timeline"]["frame"] == 32
    with pytest.raises(ValueError):
        map_source_range(project, start=2, end=1)
    with pytest.raises(ValueError):
        timeline_to_source(project, frame=999)


def test_cut_neighborhood_classification_and_selection(media):
    project, aerial = _project(media)
    neighborhood = cut_neighborhood(project, frame=30)
    assert neighborhood["kind"] == "cut_neighborhood"
    assert neighborhood["frame"] == 30
    boundaries = {row["track"]: row for row in neighborhood["boundaries"]}
    assert boundaries["V3"]["at"] == 30
    assert boundaries["V3"]["outgoing"]["clip"] == "pre"
    assert boundaries["V3"]["incoming"]["clip"] == "fast"
    assert isinstance(boundaries["V3"]["incoming"]["handle_before"], int)
    assert isinstance(boundaries["V3"]["outgoing"]["handle_after"], int)
    assert boundaries["V3"]["affected"] == [{"start": 30, "end": 31}]
    gaps = [row for row in neighborhood["gaps"] if row["track"] == "V1"]
    assert gaps and gaps[0]["gap_frames"] == 5 and gaps[0]["kind"] == "gap"
    assert any(marker["id"] == "beat-1" for marker in neighborhood["markers"])
    assert any(item["id"] == "keep" for item in neighborhood["protected"])
    tracks = {row["track"]: row for row in neighborhood["tracks"]}
    assert [clip["clip"] for clip in tracks["V1"]["clips"]] == ["c1", "c2"]
    assert neighborhood["hints"][0]["action"] == "inspect"
    json.dumps(neighborhood)

    card_region = {"x": 0.8, "y": 0.5, "width": 0.15, "height": 0.15}
    verdict = classify_region(project, media, 5, card_region)
    assert verdict["verdict"] == "editable_title"
    assert verdict["editable_text"] is True
    top = verdict["objects"][0]
    assert top["classification"] == "editable_title" and top["baked"] is False
    assert top["clip"] == "title" and top["track"] == "Titles"
    assert top["text"] == "OpenScissors Title"
    assert len(top["bbox"]) == 4 and all(0.0 <= value <= 1.0 for value in top["bbox"])
    media_verdict = classify_region(
        project, media, 5, {"x": 0.08, "y": 0.08, "width": 0.15, "height": 0.15}
    )
    assert media_verdict["verdict"] == "baked_picture"
    assert media_verdict["baked_text"] is True
    assert media_verdict["editable_text"] is False
    caption_verdict = classify_region(
        project, media, 5, {"x": 0.2, "y": 0.78, "width": 0.5, "height": 0.16}
    )
    assert caption_verdict["verdict"] == "editable_caption"
    assert caption_verdict["objects"][0]["id"] == "caption:main:cue-open"
    json.dumps(caption_verdict)

    selected_frame = select(project, media, frame=10)
    assert selected_frame["count"] >= 5
    kinds = {match["classification"] for match in selected_frame["matches"]}
    assert {"baked_picture", "editable_title", "editable_caption", "marker"} <= kinds
    matched_ids = {match["id"] for match in selected_frame["matches"]}
    assert "marker:main:beat-1" in matched_ids
    assert "caption:main:cue-open" in matched_ids

    region_matches = select(project, media, frame=5, region=card_region)
    title_match = next(
        match
        for match in region_matches["matches"]
        if match["id"].endswith(":Titles:title")
    )
    assert title_match["classification"] == "editable_title"
    assert title_match["overlap"] > 0.5
    assert any(
        match["classification"] == "baked_picture"
        for match in region_matches["matches"]
    )
    with pytest.raises(ValueError):
        select(project, media, frame=5, region=card_region, require_unique=True)

    caption_hit = select(project, media, transcript="WATERMARK")
    assert [match["kind"] for match in caption_hit["matches"]] == ["caption"]
    assert caption_hit["matches"][0]["id"] == "caption:main:cue-open"
    card_hit = select(project, media, transcript="openscissors")
    assert card_hit["matches"][0]["kind"] == "title"
    assert card_hit["matches"][0]["line_indexes"] == [0]
    claim = select(project, media, transcript="Computer")
    assert claim["matches"] and any(
        match["classification"] == "observation_occurrence"
        and match["observation"] == "obs-ok"
        and match["source"]["valid"] is True
        for match in claim["matches"]
    )
    stale = select(project, media, transcript="Stale phrase")
    assert stale["warnings"] and "stale" in stale["warnings"][0]
    assert stale["matches"][0]["source"]["valid"] is False

    source_hits = select(project, media, source={"start": 0.0, "end": 0.2, "asset": "aerial"})
    assert source_hits["matches"]
    occurrence = source_hits["matches"][0]
    assert occurrence["kind"] == "occurrence"
    assert occurrence["id"].startswith("occurrence:main:")
    assert occurrence["source"]["start"] == "0"
    assert occurrence["timeline"]["start"] >= 0
    with pytest.raises(ValueError):
        select(project, media)
    with pytest.raises(ValueError):
        select(project, media, region=card_region)
    with pytest.raises(ValueError):
        select(project, media, frame=10, require_unique=True)
    json.dumps(selected_frame)
    json.dumps(claim)
    json.dumps(source_hits)
