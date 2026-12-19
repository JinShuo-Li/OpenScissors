"""Interchange export/import tests: EDL, FCPXML and OpenTimelineIO."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from fractions import Fraction

import pytest

from openscissors.captions import Cue, Emphasis, Style
from openscissors.effects import Card, CardText, Transition
from openscissors.interchange import (
    EXTENSION_FORMAT,
    FORMAT_VERSION,
    LOSS_REPORT_FORMAT,
    OTIO_EXTENSION_KEY,
    add_commands,
    execute,
    export_edl,
    export_fcpxml,
    export_interchange,
    export_otio,
    import_edl,
    import_fcpxml,
    import_interchange,
    import_otio,
    round_trip,
    write_interchange,
)
from openscissors.model import (
    Anchor,
    Asset,
    Clip,
    ComponentInstance,
    Marker,
    Observation,
    Project,
    ProtectedRange,
    SavedSelection,
    Sequence,
    Track,
)
from openscissors.sound import Mix
from openscissors.store import Store
from openscissors.timing import FrameRange

FPS = Fraction(30000, 1001)
FORMATS = ("edl", "fcpxml", "otio")

EXPECTED_RICH_LOSS_CODES = {
    "edl": {
        "asset.still",
        "audio.filter",
        "audio.loudness",
        "audio.master",
        "caption.style",
        "captions.unsupported",
        "clip.anchor",
        "clip.enabled",
        "embedded.asset",
        "layer.unsupported",
        "marker.unsupported",
        "nested.sequence",
        "project.components",
        "project.observations",
        "project.other_sequences",
        "rate.speed",
        "sequence.background",
        "sequence.protected",
        "sequence.resolution",
        "sequence.sample_rate",
        "sequence.selections",
        "time.source_offset",
        "track.muted",
        "transition.kind",
        "transition.parameters",
    },
    "fcpxml": {
        "audio.filter",
        "audio.loudness",
        "audio.master",
        "caption.style",
        "captions.unsupported",
        "clip.anchor",
        "clip.enabled",
        "embedded.asset",
        "layer.compositing",
        "nested.sequence",
        "project.components",
        "project.observations",
        "project.other_sequences",
        "rate.speed",
        "sequence.background",
        "sequence.protected",
        "sequence.selections",
        "track.muted",
        "transition.kind",
        "transition.parameters",
    },
    "otio": {
        "audio.filter",
        "audio.loudness",
        "audio.master",
        "caption.style",
        "captions.unsupported",
        "clip.anchor",
        "clip.enabled",
        "embedded.asset",
        "layer.compositing",
        "nested.sequence",
        "project.components",
        "project.observations",
        "project.other_sequences",
        "sequence.background",
        "sequence.canvas",
        "sequence.protected",
        "sequence.sample_rate",
        "sequence.selections",
        "time.source_offset",
        "track.muted",
        "transition.kind",
        "transition.parameters",
    },
}


def rich_project() -> Project:
    assets = (
        Asset(
            id="cam",
            path="media/cam.mkv",
            duration=12,
            streams=("video", "audio"),
        ),
        Asset(id="still", kind="image", path="media/still.png"),
        Asset(id="slate", kind="solid", solid="#112233"),
        Asset(id="title", kind="card", card=Card(lines=(CardText(text="Hi"),))),
    )
    child = Sequence(
        id="child",
        fps=FPS,
        width=320,
        height=180,
        tracks=(
            Track(
                id="CV",
                kind="video",
                clips=(
                    Clip(id="child_clip", asset="cam", span={"start": 0, "end": 12}),
                ),
            ),
        ),
    )
    main = Sequence(
        id="main",
        fps=FPS,
        sample_rate=48000,
        width=640,
        height=360,
        background="#102030",
        markers=(
            Marker(id="mk1", kind="beat", at=10, text="beat"),
            Marker(id="mk2", at=82, text="nested"),
        ),
        protected=(ProtectedRange(id="pr", span={"start": 0, "end": 10}),),
        selections=(SavedSelection(id="sel", span={"start": 5, "end": 15}),),
        styles=(
            Style(),
            Style(
                name="Warm",
                color="#FFCC00",
                size=60,
                outline_color="#112233",
            ),
        ),
        cues=(
            Cue(
                id="cue1",
                span={"start": 10, "end": 25},
                text="Hello world",
                style="Warm",
                speaker="Host",
                position=(50, 80),
                fade_ms=(100, 100),
                emphasis=(Emphasis(start=0, end=5, style="Warm"),),
            ),
        ),
        master=Mix(highpass=80),
        lufs=-14.0,
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="a",
                        asset="cam",
                        source_in=Fraction(1, 100),
                        span={"start": 0, "end": 30},
                    ),
                    Clip(
                        id="b",
                        asset="still",
                        span={"start": 30, "end": 50},
                        transition=Transition(kind="wipe", frames=6, feather=0.2),
                    ),
                    Clip(
                        id="c",
                        asset="slate",
                        span={"start": 60, "end": 80},
                        enabled=False,
                        rate=2,
                        anchor=Anchor(target="a", offset=60),
                    ),
                    Clip(
                        id="nested",
                        nested=True,
                        asset="child",
                        span={"start": 80, "end": 92},
                    ),
                ),
            ),
            Track(
                id="V2",
                kind="video",
                muted=True,
                clips=(
                    Clip(id="overlay", asset="still", span={"start": 0, "end": 50}),
                ),
            ),
            Track(
                id="A1",
                kind="audio",
                mix=Mix(gain_db=-2),
                clips=(
                    Clip(
                        id="tone",
                        asset="cam",
                        span={"start": 0, "end": 50},
                        mix=Mix(gain_db=-3),
                    ),
                ),
            ),
        ),
    )
    return Project(
        revision=3,
        assets=assets,
        sequences=(child, main),
        observations=(
            Observation(
                id="o1",
                kind="word",
                asset="cam",
                stream="audio",
                start=0,
                end=1,
                text="Hi",
            ),
        ),
        components=(ComponentInstance(id="ci", component="demo", version="1.0"),),
    )


def simple_project() -> Project:
    return Project(
        revision=2,
        assets=(
            Asset(
                id="cam",
                path="media/cam.mkv",
                duration=10,
                streams=("video", "audio"),
            ),
        ),
        sequences=(
            Sequence(
                id="main",
                fps=FPS,
                markers=(Marker(id="mk", at=10, text="m"),),
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(
                                id="a",
                                asset="cam",
                                span={"start": 0, "end": 12},
                                source_in=Fraction(1, 100),
                            ),
                            Clip(
                                id="b",
                                asset="cam",
                                span={"start": 15, "end": 30},
                                source_in=Fraction(2),
                                rate=Fraction(2),
                            ),
                        ),
                    ),
                    Track(
                        id="A1",
                        kind="audio",
                        clips=(
                            Clip(
                                id="tone",
                                asset="cam",
                                span={"start": 0, "end": 30},
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )


def layered_project() -> Project:
    return Project(
        assets=(
            Asset(
                id="cam",
                path="media/cam.mkv",
                duration=10,
                streams=("video", "audio"),
            ),
        ),
        sequences=(
            Sequence(
                id="main",
                fps=FPS,
                width=640,
                height=360,
                markers=(Marker(id="mk", at=5, text="marker"),),
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(id="a", asset="cam", span={"start": 0, "end": 20}),
                            Clip(
                                id="b",
                                asset="cam",
                                span={"start": 20, "end": 50},
                                source_in=2,
                                transition=Transition(kind="dissolve", frames=6),
                            ),
                        ),
                    ),
                    Track(
                        id="V2",
                        kind="video",
                        clips=(
                            Clip(
                                id="overlay",
                                asset="cam",
                                span={"start": 5, "end": 25},
                            ),
                        ),
                    ),
                    Track(
                        id="A1",
                        kind="audio",
                        clips=(
                            Clip(id="tone", asset="cam", span={"start": 0, "end": 50}),
                        ),
                    ),
                ),
            ),
        ),
    )


def _edl_standard_and_extension(content: str) -> tuple[str, dict]:
    match = re.search(r"^\* OSC EXTENSION: ([A-Za-z0-9+/=]+)$", content, re.M)
    assert match is not None
    standard = re.sub(r"^\* OSC EXTENSION: [A-Za-z0-9+/=]+\n?", "", content, flags=re.M)
    payload = json.loads(base64.b64decode(match.group(1), validate=True).decode("utf8"))
    return standard, payload


def _independent_tc_frames(label: str, fps: Fraction) -> int:
    hours, minutes, seconds, frames = (
        int(part) for part in re.split(r"[:;]", label)
    )
    nominal = round(fps)
    adjusted = ((hours * 60 + minutes) * 60 + seconds) * nominal + frames
    if fps in (Fraction(30000, 1001), Fraction(60000, 1001)):
        assert ";" in label
        skip = nominal // 15
        total_minutes = hours * 60 + minutes
        dropped = skip * (total_minutes - total_minutes // 10)
        return adjusted - dropped
    assert ":" in label
    return adjusted


def _rational_seconds(value: str) -> Fraction:
    assert value.endswith("s")
    body = value[:-1]
    if "/" in body:
        num, den = body.split("/", 1)
        return Fraction(int(num), int(den))
    return Fraction(body)


def _independent_otio_schema(document: dict) -> dict:
    known = {
        "Timeline.1",
        "Stack.1",
        "Track.1",
        "Clip.1",
        "Gap.1",
        "Transition.1",
        "LinearTimeWarp.1",
        "ExternalReference.1",
        "TimeRange.1",
        "RationalTime.1",
        "Marker.2",
    }
    counts: dict[str, int] = {}
    rationals = 0

    def visit(value):
        nonlocal rationals
        if isinstance(value, dict):
            schema = value.get("OTIO_SCHEMA")
            if schema is not None:
                assert schema in known, schema
                counts[schema] = counts.get(schema, 0) + 1
                if schema == "RationalTime.1":
                    assert isinstance(value["rate"], (int, float)) and value["rate"] > 0
                    assert isinstance(value["value"], (int, float))
                    assert math.isfinite(float(value["value"]))
                    assert math.isfinite(float(value["rate"]))
                    rationals += 1
                if schema == "TimeRange.1":
                    assert value["start_time"]["OTIO_SCHEMA"] == "RationalTime.1"
                    assert value["duration"]["OTIO_SCHEMA"] == "RationalTime.1"
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(document)
    assert counts.get("Timeline.1") == 1
    assert counts.get("Stack.1") == 1
    assert rationals > 0
    return counts


def test_export_envelopes_and_loss_reports():
    project = rich_project()
    for fmt in FORMATS:
        result = export_interchange(project, fmt)
        assert result["format"] == fmt
        assert result["version"] == FORMAT_VERSION[fmt]
        assert result["sequence"] == "main"
        assert result["revision"] == 3
        assert result["window"] is None
        assert result["extensions"] is True
        assert isinstance(result["content"], str) and result["content"]
        report = result["loss_report"]
        assert report["format"] == LOSS_REPORT_FORMAT
        assert report["target"] == fmt
        assert report["extensions"] is True
        assert report["count"] == len(result["losses"]) == result["loss_count"]
        codes = {entry["code"] for entry in report["losses"]}
        assert codes == EXPECTED_RICH_LOSS_CODES[fmt]
        assert report["has_unsupported"] is True
        assert set(report["counts"]["by_category"]) >= {
            "asset",
            "audio",
            "caption",
            "clip",
            "effect",
            "layer",
            "metadata",
            "nested",
            "track",
            "transition",
        }
        assert sum(report["counts"]["by_severity"].values()) == report["count"]
        for entry in report["losses"]:
            assert set(entry) == {
                "code",
                "category",
                "severity",
                "target",
                "message",
                "preserved_by_extension",
                "details",
            }
            assert entry["severity"] in ("lossy", "approximated", "unsupported")
            assert entry["category"]
            assert entry["target"]
            assert entry["message"]
            assert isinstance(entry["details"], dict)
            assert entry["preserved_by_extension"] is True
        # Extensions off: losses are identical but marked not preserved.
        plain = export_interchange(project, fmt, include_extensions=False)
        assert plain["extensions"] is False
        assert plain["loss_report"]["extensions"] is False
        assert plain["loss_count"] == result["loss_count"]
        assert all(
            entry["preserved_by_extension"] is False
            for entry in plain["loss_report"]["losses"]
        )
        assert "openscissors-extension" not in plain["content"]
        assert "openscissors_extension" not in plain["content"]
        assert "OSC EXTENSION" not in plain["content"]


def test_extension_roundtrip_and_windows_all_formats():
    project = rich_project()
    for fmt in FORMATS:
        result = round_trip(project, fmt)
        assert result["equal"] is True, result["differences"]
        assert result["differences"] == []
        assert result["export"]["loss_count"] > 0
        assert result["import"]["extension"] == {
            "present": True,
            "applied": True,
            "stale": False,
        }
        assert result["import"]["warnings"] == []
        imported, report = import_interchange(
            export_interchange(project, fmt)["content"], fmt
        )
        assert imported == project
        assert report["sequence"] == "main"
        assert report["tracks"] == 3
        for window, expected_window in (
            ({"start": 5, "end": 25}, {"start": 5, "end": 25}),
            (FrameRange(start=15, end=45), {"start": 15, "end": 45}),
        ):
            windowed = round_trip(project, fmt, window=window)
            assert windowed["equal"] is True, windowed["differences"]
            assert windowed["export"]["window"] == expected_window
            imported_window, report_window = import_interchange(
                export_interchange(project, fmt, window=window)["content"], fmt
            )
            assert report_window["extension"]["applied"] is True
            assert report_window["sequence"] == "main"
            assert imported_window.sequence("main").duration_frames == (
                expected_window["end"] - expected_window["start"]
            )
    with pytest.raises(ValueError):
        export_interchange(project, "edl", window={"start": 0, "end": 500})
    with pytest.raises(ValueError):
        export_interchange(project, "otio", window={"start": 10, "end": 10})


def test_window_without_extensions_reports_clipped_transitions():
    project = Project(
        assets=(
            Asset(
                id="cam",
                path="media/cam.mkv",
                duration=12,
                streams=("video", "audio"),
            ),
        ),
        sequences=(
            Sequence(
                id="main",
                fps=FPS,
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(id="a", asset="cam", span={"start": 0, "end": 20}),
                            Clip(
                                id="b",
                                asset="cam",
                                span={"start": 20, "end": 50},
                                source_in=2,
                                transition=Transition(kind="dissolve", frames=6),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    for fmt in FORMATS:
        result = export_interchange(
            project, fmt, window={"start": 22, "end": 45}, include_extensions=False
        )
        clipped = [
            loss for loss in result["losses"] if loss["code"] == "transition.clipped"
        ]
        assert len(clipped) == 1
        assert clipped[0]["severity"] == "lossy"
        assert clipped[0]["details"] == {"frames": 6, "kind": "dissolve"}
        assert result["window"] == {"start": 22, "end": 45}
        trip = round_trip(
            project, fmt, window={"start": 22, "end": 45}, include_extensions=False
        )
        assert trip["equal"] is True
        imported, report = import_interchange(result["content"], fmt)
        assert report["clips"] == 1
        clip = imported.sequences[0].tracks[0].clips[0]
        assert clip.span == FrameRange(start=0, end=23)
        assert clip.transition is None


def test_native_roundtrips_without_extensions():
    project = simple_project()
    edl = round_trip(project, "edl", include_extensions=False)
    assert edl["equal"] is False
    assert edl["differences"] == [{"field": "markers", "original": 1, "imported": 0}]
    edl_codes = {loss["code"] for loss in edl["export"]["losses"]}
    assert {"marker.unsupported", "rate.speed", "time.source_offset"} <= edl_codes
    imported_edl, report_edl = import_interchange(
        export_interchange(project, "edl", include_extensions=False)["content"],
        "edl",
    )
    seq = imported_edl.sequence("main")
    assert seq.fps == FPS
    assert [track.id for track in seq.tracks] == ["V1", "A1"]
    assert seq.markers == ()
    video_clips = seq.tracks[0].clips
    assert [clip.span for clip in video_clips] == [
        FrameRange(start=0, end=12),
        FrameRange(start=15, end=30),
    ]
    assert video_clips[0].source_in == 0
    assert video_clips[1].source_in == Fraction(1001, 500)
    assert video_clips[1].rate == 2
    assert report_edl["events"] == 3
    assert report_edl["fcm_drop"] is True

    fcpxml = round_trip(project, "fcpxml", include_extensions=False)
    assert fcpxml["equal"] is True
    imported_fcpxml, report_fcpxml = import_interchange(
        export_interchange(project, "fcpxml", include_extensions=False)["content"],
        "fcpxml",
    )
    seq = imported_fcpxml.sequence("main")
    assert seq.fps == FPS
    assert [(m.id, m.at, m.text) for m in seq.markers] == [("marker_1", 10, "m")]
    assert [clip.span for clip in seq.tracks[0].clips] == [
        FrameRange(start=0, end=12),
        FrameRange(start=15, end=30),
    ]
    assert seq.tracks[0].clips[0].source_in == Fraction(1, 100)
    # FCPXML does not encode retime; the rate loss is reported and speed becomes 1.
    assert seq.tracks[0].clips[1].rate == 1
    assert [loss["code"] for loss in fcpxml["export"]["losses"]] == ["rate.speed"]
    assert report_fcpxml["tracks"] == 2

    otio = round_trip(project, "otio", include_extensions=False)
    assert otio["equal"] is True
    imported_otio, report_otio = import_interchange(
        export_interchange(project, "otio", include_extensions=False)["content"],
        "otio",
    )
    seq = imported_otio.sequence("main")
    assert seq.fps == FPS
    assert [(m.id, m.at, m.text) for m in seq.markers] == [("mk", 10, "m")]
    assert seq.tracks[0].clips[0].source_in == Fraction(1, 100)
    assert seq.tracks[0].clips[1].rate == 2
    assert seq.tracks[0].clips[1].source_in == Fraction(2)
    assert report_otio["tracks"] == 2
    lazy = [
        loss["code"]
        for loss in otio["export"]["losses"]
        if loss["code"] == "time.source_offset"
    ]
    assert len(lazy) == 2


def test_independent_edl_parser_checks_generated_content():
    project = layered_project()
    exported = export_interchange(project, "edl")
    content = exported["content"]
    standard, payload = _edl_standard_and_extension(content)
    digest = hashlib.sha256(standard.encode("utf8")).hexdigest()
    assert payload["format"] == EXTENSION_FORMAT
    assert payload["base_digest"] == digest
    lines = standard.splitlines()
    assert lines[0] == "TITLE: main"
    assert lines[1] == "FCM: DROP FRAME"
    assert "* OSC FPS: 30000/1001" in lines
    assert "* OSC SIZE: 640x360" in lines
    assert "* OSC SAMPLE RATE: 48000" in lines
    event_re = re.compile(
        r"^(?P<number>\d{3})\s+(?P<reel>\S+)\s+(?P<channel>[VA]\d*)\s+"
        r"(?P<code>C|D\s*\d+)\s+"
        r"(?P<src_in>\d\d:\d\d:\d\d;\d\d)\s+(?P<src_out>\d\d:\d\d:\d\d;\d\d)\s+"
        r"(?P<rec_in>\d\d:\d\d:\d\d;\d\d)\s+(?P<rec_out>\d\d:\d\d:\d\d;\d\d)$"
    )
    events = []
    current = None
    for line in lines:
        match = event_re.match(line)
        if match:
            current = match.groupdict()
            events.append(current)
        elif line.startswith("* FROM CLIP NAME: "):
            current["clip"] = line.split(": ", 1)[1]
        elif line.startswith("* OSC TRACK: "):
            current["track"] = line.split(": ", 1)[1]
        elif line.startswith("* FROM FILE: "):
            current["file"] = line.split(": ", 1)[1]
    assert [event["number"] for event in events] == ["001", "002", "003"]
    assert [event["channel"] for event in events] == ["V", "A", "V"]
    assert [event["track"] for event in events] == ["V1", "A1", "V1"]
    assert [event["clip"] for event in events] == ["a", "tone", "b"]
    by_clip = {event["clip"]: event for event in events}
    assert by_clip["a"]["code"] == "C"
    assert by_clip["tone"]["code"] == "C"
    assert by_clip["b"]["code"].startswith("D")
    assert by_clip["b"]["code"].split()[-1] == "006"
    assert _independent_tc_frames(by_clip["a"]["rec_in"], FPS) == 0
    assert _independent_tc_frames(by_clip["a"]["rec_out"], FPS) == 20
    assert _independent_tc_frames(by_clip["tone"]["rec_in"], FPS) == 0
    assert _independent_tc_frames(by_clip["tone"]["rec_out"], FPS) == 50
    assert _independent_tc_frames(by_clip["b"]["rec_in"], FPS) == 20
    assert _independent_tc_frames(by_clip["b"]["rec_out"], FPS) == 50
    # Independent replay of record ranges proves half-open frame windows.
    for event in events:
        rec_in = _independent_tc_frames(event["rec_in"], FPS)
        rec_out = _independent_tc_frames(event["rec_out"], FPS)
        assert rec_out > rec_in
    assert sum(
        _independent_tc_frames(event["rec_out"], FPS)
        - _independent_tc_frames(event["rec_in"], FPS)
        for event in events
    ) == (20 + 50 + 30)


def test_edl_drop_frame_and_rational_timebase_loss():
    drop_project = simple_project()
    drop = export_interchange(drop_project, "edl", include_extensions=False)
    assert "FCM: DROP FRAME" in drop["content"]
    assert ";" in drop["content"]
    assert "timebase.approximated" not in {loss["code"] for loss in drop["losses"]}
    reimported, report = import_interchange(drop["content"], "edl")
    assert reimported.sequence("main").fps == FPS
    assert report["fcm_drop"] is True

    rational = Project(
        assets=(
            Asset(
                id="cam",
                path="cam.mkv",
                duration=4,
                streams=("video",),
            ),
        ),
        sequences=(
            Sequence(
                id="main",
                fps=Fraction(24000, 1001),
                markers=(),
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(id="a", asset="cam", span={"start": 0, "end": 24}),
                        ),
                    ),
                ),
            ),
        ),
    )
    exported = export_interchange(rational, "edl", include_extensions=False)
    assert "FCM: NON-DROP FRAME" in exported["content"]
    assert "timebase.approximated" in {loss["code"] for loss in exported["losses"]}
    content = exported["content"].replace("* OSC FPS: 24000/1001\n", "")
    imported, report = import_interchange(content, "edl", fps="24000/1001")
    assert imported.sequence("main").fps == Fraction(24000, 1001)
    assert report["fps"] == "24000/1001"


HAND_EDL = """TITLE: hand
FCM: NON-DROP FRAME
001  AX       V     C        00:00:01:00 00:00:02:00 00:00:00:00 00:00:01:00
* FROM CLIP NAME: first
* FROM FILE: media/a.mov
* OSC TRACK: V1
* OSC ASSET: alpha
002  AX       V     D    010 00:00:05:00 00:00:06:00 00:00:01:00 00:00:02:00
* FROM CLIP NAME: second
* FROM FILE: media/b.png
* OSC TRACK: V1
* OSC ASSET: beta
* OSC KIND: image
"""


def test_edl_fixture_import():
    project, report = import_edl(HAND_EDL, fps=25)
    assert report["events"] == 2
    assert report["fps"] == "25"
    assert report["fcm_drop"] is False
    assert report["sequence"] == "hand"
    assert report["tracks"] == 1
    assert report["clips"] == 2
    seq = project.sequence("hand")
    assert seq.fps == Fraction(25)
    assert seq.sample_rate == 48000
    track = seq.tracks[0]
    assert (track.id, track.kind) == ("V1", "video")
    first, second = track.clips
    assert (first.id, first.asset) == ("first", "alpha")
    assert first.span == FrameRange(start=0, end=25)
    assert first.source_in == Fraction(1)
    assert first.transition is None
    assert (second.id, second.asset) == ("second", "beta")
    assert second.span == FrameRange(start=25, end=50)
    assert second.source_in == Fraction(5)
    assert second.transition == Transition(kind="dissolve", frames=10)
    assert project.asset("alpha").kind == "media"
    assert project.asset("alpha").path == "media/a.mov"
    assert project.asset("alpha").duration >= 2
    assert project.asset("beta").kind == "image"
    assert project.asset("beta").path == "media/b.png"

    # A separate minimal drop-frame EDL without OSC FPS infers 30000/1001.
    minimal_drop = (
        "TITLE: drop\nFCM: DROP FRAME\n"
        "001  AX       V     C        00:00:00;00 00:00:01;00 00:00:00;00 00:00:01;00\n"
        "* FROM CLIP NAME: one\n* FROM FILE: media/a.mov\n* OSC ASSET: alpha\n"
    )
    imported, drop_report = import_edl(minimal_drop)
    assert drop_report["fcm_drop"] is True
    assert drop_report["fps"] == "30000/1001"
    assert imported.sequences[0].fps == FPS
    assert imported.sequences[0].tracks[0].clips[0].span == FrameRange(start=0, end=30)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("TITLE: x\n001 bad line\n", "Malformed EDL event"),
        ("TITLE: x\n001 A V C 00:00:00:00 bad\n", "Malformed EDL event timecodes"),
        ("TITLE: x\nFCM: PAL\n", "Unsupported EDL FCM"),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX X C 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n",
            "Unsupported EDL channel",
        ),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX V X 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n",
            "Unsupported EDL transition code",
        ),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX V D    000 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n",
            "transition duration must be positive",
        ),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX A D    004 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n"
            "002 AX A C 00:00:01:00 00:00:02:00 00:00:01:00 00:00:02:00\n",
            "transition",
        ),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX V C 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n"
            "002 AX V D    004 00:00:01:00 00:00:02:00 00:00:02:00 00:00:03:00\n",
            "adjacent clips",
        ),
        (
            "TITLE: x\nFCM: NON-DROP FRAME\n"
            "001 AX V C 00:00:00:00 00:00:02:00 00:00:00:00 00:00:02:00\n"
            "002 AX V C 00:00:00:00 00:00:02:00 00:00:01:00 00:00:03:00\n",
            "Overlapping EDL events",
        ),
        (
            "TITLE: x\n* OSC SIZE: huge\n",
            "Invalid OSC SIZE",
        ),
        (
            "TITLE: x\n* OSC FPS: nope\n",
            "EDL FPS",
        ),
        (
            "TITLE: x\n* OSC EXTENSION: aGVsbG8=\n",
            "Invalid OpenScissors interchange extension payload",
        ),
        (
            "TITLE: x\n* OSC EXTENSION: "
            + base64.b64encode(b'{"format":"other"}').decode("ascii")
            + "\n",
            "Unsupported OpenScissors interchange extension payload",
        ),
    ],
)
def test_edl_rejects_invalid_fixtures(content, message):
    with pytest.raises(ValueError, match=message):
        import_edl(content, fps=30)


def test_edl_rejects_invalid_asset_kind_and_stale_extension():
    bad_kind = (
        "TITLE: x\nFCM: NON-DROP FRAME\n"
        "001 AX V C 00:00:00:00 00:00:01:00 00:00:00:00 00:00:01:00\n"
        "* FROM CLIP NAME: one\n* FROM FILE: media/a.mov\n* OSC KIND: audio\n"
    )
    with pytest.raises(ValueError, match="Invalid EDL OSC KIND"):
        import_edl(bad_kind, fps=30)

    exported = export_interchange(rich_project(), "edl")["content"]
    edited = exported.replace("* FROM CLIP NAME: a\n", "* FROM CLIP NAME: edited\n", 1)
    assert edited != exported
    project, report = import_edl(edited)
    assert report["extension"]["present"] is True
    assert report["extension"]["applied"] is False
    assert report["extension"]["stale"] is True
    assert report["warnings"] and "digest" in report["warnings"][0]
    # Native timeline is used; rich-only markers/cues are absent.
    seq = project.sequences[0]
    assert seq.markers == ()
    assert seq.cues == ()
    assert seq.tracks[0].clips[0].id == "edited"


HAND_FCPXML = """<?xml version="1.0" encoding="UTF-8"?>
<fcpxml version="1.9">
  <resources>
    <format id="r1" frameDuration="1001/30000s" width="320" height="180"/>
    <asset id="r2" name="cam" start="0s" duration="10s" hasVideo="1" hasAudio="1">
      <media-rep kind="original-media" src="file:///media/cam.mkv"/>
    </asset>
  </resources>
  <library>
    <event name="e">
      <project name="Hand">
        <sequence format="r1" duration="1s" tcStart="0s" tcFormat="DF" name="hand">
          <spine>
            <asset-clip ref="r2" offset="0s" name="a" start="1001/30000s" duration="4004/30000s"/>
            <asset-clip ref="r2" offset="4004/30000s" name="b" start="2002/30000s" duration="4004/30000s"/>
            <transition name="Dissolve" offset="3003/30000s" duration="2002/30000s"/>
          </spine>
          <marker start="3003/30000s" duration="1/30000s" value="cue"/>
        </sequence>
      </project>
    </event>
  </library>
</fcpxml>
"""


def test_independent_fcpxml_parser_checks_generated_document():
    exported = export_interchange(layered_project(), "fcpxml")
    content = exported["content"]
    root = ET.fromstring(content)
    assert root.tag == "fcpxml"
    assert root.attrib["version"] == "1.9"
    resources = root.find("resources")
    assert resources is not None
    formats = resources.findall("format")
    assert len(formats) == 1
    fmt = formats[0]
    assert fmt.attrib["frameDuration"] == "1001/30000s"
    assert fmt.attrib["width"] == "640"
    assert fmt.attrib["height"] == "360"
    assets = resources.findall("asset")
    assert len(assets) == 1
    assert assets[0].attrib["name"] == "cam"
    assert assets[0].attrib["duration"] == "10s"
    assert assets[0].attrib["hasVideo"] == "1"
    assert assets[0].attrib["hasAudio"] == "1"
    media_rep = assets[0].find("media-rep")
    assert media_rep is not None and media_rep.attrib["src"] == "media/cam.mkv"
    effects = resources.findall("effect")
    assert len(effects) == 1
    assert effects[0].attrib["name"] == "Cross Dissolve"
    sequence = root.find(".//sequence")
    assert sequence is not None
    assert sequence.attrib["format"] == fmt.attrib["id"]
    assert sequence.attrib["tcFormat"] == "DF"
    assert sequence.attrib["name"] == "main"
    assert _rational_seconds(sequence.attrib["duration"]) == Fraction(50, 1) / FPS
    spine = sequence.find("spine")
    assert spine is not None
    clips = spine.findall("asset-clip")
    assert [clip.attrib["name"] for clip in clips] == ["a", "b", "overlay", "tone"]
    primary, incoming, overlay, tone = clips
    assert "lane" not in primary.attrib
    assert incoming.attrib.get("lane") is None
    assert overlay.attrib["lane"] == "1"
    assert tone.attrib["lane"] == "-1"
    assert _rational_seconds(primary.attrib["offset"]) == 0
    assert _rational_seconds(primary.attrib["duration"]) == Fraction(20, 1) / FPS
    assert _rational_seconds(incoming.attrib["offset"]) == Fraction(20, 1) / FPS
    assert _rational_seconds(incoming.attrib["start"]) == Fraction(2)
    transitions = spine.findall("transition")
    assert len(transitions) == 1
    assert transitions[0].attrib["name"] == "Cross Dissolve"
    assert _rational_seconds(transitions[0].attrib["duration"]) == Fraction(6, 1) / FPS
    assert _rational_seconds(transitions[0].attrib["offset"]) == Fraction(17, 1) / FPS
    markers = sequence.findall("marker")
    assert len(markers) == 1
    assert markers[0].attrib["value"] == "marker"
    assert _rational_seconds(markers[0].attrib["start"]) == Fraction(5, 1) / FPS
    assert "<!-- openscissors-extension: " in content
    assert content.count("<!-- openscissors-extension:") == 1
    plain = export_interchange(layered_project(), "fcpxml", include_extensions=False)
    assert "openscissors-extension" not in plain["content"]
    ET.fromstring(plain["content"])


def test_fcpxml_fixture_import():
    project, report = import_fcpxml(HAND_FCPXML)
    assert report["sequence"] == "hand"
    assert report["tracks"] == 1
    assert report["clips"] == 2
    assert report["markers"] == 1
    assert report["fps"] == "30000/1001"
    assert report["extension"] == {"present": False, "applied": False, "stale": False}
    assert report["warnings"] == []
    seq = project.sequence("hand")
    assert seq.fps == FPS
    assert (seq.width, seq.height) == (320, 180)
    assert len(seq.tracks) == 1
    track = seq.tracks[0]
    assert (track.id, track.kind) == ("V1", "video")
    first, second = track.clips
    assert (first.id, first.span) == ("a", FrameRange(start=0, end=4))
    assert first.source_in == Fraction(1001, 30000)
    assert first.transition is None
    assert (second.id, second.span) == ("b", FrameRange(start=4, end=8))
    assert second.source_in == Fraction(2002, 30000)
    assert second.transition == Transition(kind="dissolve", frames=2)
    assert [(marker.id, marker.at, marker.text) for marker in seq.markers] == [
        ("marker_1", 3, "cue")
    ]
    asset = project.asset("cam")
    assert asset.path == "/media/cam.mkv"
    assert asset.duration == Fraction(10)
    assert asset.streams == ("video", "audio")


def _fcpxml_document(resources: str, spine: str = "", extra: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<fcpxml version="1.9">\n'
        f"  <resources>{resources}</resources>\n"
        '  <library><event name="e"><project name="P"><sequence format="r1" name="main">'
        f"<spine>{spine}</spine>{extra}</sequence></project></event></library>\n"
        "</fcpxml>\n"
    )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("<fcpxml><resources/>", "Invalid FCPXML document"),
        ("<notfcpxml/>", "FCPXML root element must be 'fcpxml'"),
        (
            "<fcpxml><library/></fcpxml>",
            "FCPXML document is missing resources",
        ),
        (
            _fcpxml_document('<asset id="r2" name="a" hasVideo="1"/>'),
            "requires a format frameDuration",
        ),
        (
            '<?xml version="1.0" encoding="UTF-8"?>\n<fcpxml version="1.9">'
            '<resources><format id="r1" frameDuration="1001/30000s" width="64" '
            'height="48"/></resources><library><event><project><sequence format="r1" '
            'name="main"></sequence></project></event></library></fcpxml>',
            "sequence is missing a spine",
        ),
        (
            _fcpxml_document(
                '<format id="r1" frameDuration="1001/30000s" width="64" height="48"/>',
                '<asset-clip ref="missing" offset="0s" duration="1s"/>',
            ),
            "unknown resource",
        ),
        (
            _fcpxml_document(
                '<format id="r1" frameDuration="1001/30000s" width="64" height="48"/>'
                '<asset id="r2" name="a" duration="10s" hasVideo="1"/>',
                '<asset-clip ref="r2" offset="0s" name="a" duration="1s"/>'
                '<unknown offset="0s"/>',
            ),
            "Unsupported FCPXML spine element",
        ),
        (
            _fcpxml_document(
                '<format id="r1" frameDuration="1001/30000s" width="64" height="48"/>'
                '<asset id="r2" name="a" duration="10s" hasVideo="1"/>',
                '<asset-clip ref="r2" offset="0s" name="a" duration="1s"/>'
                '<transition name="Dissolve" offset="2002/30000s" '
                'duration="1001/30000s"/>',
            ),
            "does not align",
        ),
        (
            _fcpxml_document(
                '<format id="r1" frameDuration="1001/30000s" width="64" height="48"/>'
                '<asset id="r2" name="a" duration="10s" hasVideo="1"/>',
                "\n  <!-- openscissors-extension: aGVsbG8= -->\n",
            ),
            "Invalid OpenScissors interchange extension payload",
        ),
    ],
)
def test_fcpxml_rejects_invalid_fixtures(content, message):
    with pytest.raises(ValueError, match=message):
        import_fcpxml(content)


def test_fcpxml_stale_extension_and_marker_rounding_warning():
    exported = export_interchange(rich_project(), "fcpxml")["content"]
    edited = exported.replace('name="a"', 'name="edited"', 1)
    assert edited != exported
    project, report = import_fcpxml(edited)
    assert report["extension"]["stale"] is True
    assert report["extension"]["applied"] is False
    assert any("digest" in warning for warning in report["warnings"])
    assert project.sequences[0].cues == ()

    fractional = HAND_FCPXML.replace(
        '<marker start="3003/30000s"', '<marker start="1001/60000s"'
    )
    _, report = import_fcpxml(fractional)
    assert any("rounded" in warning for warning in report["warnings"])



def test_independent_otio_schema_checks_generated_document():
    project = layered_project()
    exported = export_interchange(project, "otio")
    document = json.loads(exported["content"])
    counts = _independent_otio_schema(document)
    assert counts["Timeline.1"] == 1
    assert counts["Stack.1"] == 1
    assert counts["Track.1"] == 3
    assert counts["Clip.1"] == 4
    assert counts["Transition.1"] == 1
    assert counts.get("LinearTimeWarp.1", 0) == 0
    assert counts["Marker.2"] == 1
    assert document["name"] == "main"
    assert document["metadata"]["openscissors"] == {
        "fps": str(FPS),
        "revision": 0,
        "sequence": "main",
    }
    stack = document["tracks"]
    assert stack["OTIO_SCHEMA"] == "Stack.1"
    assert stack["metadata"]["openscissors"]["duration_frames"] == 50
    assert stack["metadata"]["openscissors"]["fps"] == str(FPS)
    assert [track["name"] for track in stack["children"]] == ["V1", "V2", "A1"]
    assert [track["kind"] for track in stack["children"]] == ["Video", "Video", "Audio"]
    v1 = stack["children"][0]
    first_clip = v1["children"][0]
    assert first_clip["OTIO_SCHEMA"] == "Clip.1"
    assert first_clip["name"] == "a"
    assert first_clip["source_range"]["duration"]["value"] == 20.0
    assert first_clip["media_reference"]["OTIO_SCHEMA"] == "ExternalReference.1"
    assert first_clip["media_reference"]["target_url"] == "media/cam.mkv"
    transition = v1["children"][1]
    assert transition["OTIO_SCHEMA"] == "Transition.1"
    assert transition["in_offset"]["value"] == 3.0
    assert transition["out_offset"]["value"] == 3.0
    assert transition["metadata"]["openscissors"]["kind"] == "dissolve"
    second_clip = v1["children"][2]
    assert second_clip["name"] == "b"
    assert second_clip["source_range"]["start_time"]["value"] == pytest.approx(
        2 * float(FPS)
    )
    assert second_clip["metadata"]["openscissors"]["source_in"] == "2"
    marker = stack["markers"][0]
    assert marker["OTIO_SCHEMA"] == "Marker.2"
    assert marker["metadata"]["openscissors"] == {
        "at": 5,
        "id": "mk",
        "kind": "event",
        "text": "marker",
    }
    payload = document["metadata"][OTIO_EXTENSION_KEY]
    assert payload["format"] == EXTENSION_FORMAT
    without_extension = {
        **document,
        "metadata": {
            key: value
            for key, value in document["metadata"].items()
            if key != OTIO_EXTENSION_KEY
        },
    }
    canonical = (
        json.dumps(
            without_extension,
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    assert payload["base_digest"] == hashlib.sha256(canonical.encode("utf8")).hexdigest()
    plain = json.loads(
        export_interchange(project, "otio", include_extensions=False)["content"]
    )
    assert OTIO_EXTENSION_KEY not in plain["metadata"]
    _independent_otio_schema(plain)

    speed = json.loads(
        export_interchange(simple_project(), "otio", include_extensions=False)["content"]
    )
    v1_speed = speed["tracks"]["children"][0]["children"]
    assert v1_speed[1]["OTIO_SCHEMA"] == "Gap.1"
    effects = v1_speed[2]["effects"]
    assert len(effects) == 1
    warp = effects[0]
    assert warp["OTIO_SCHEMA"] == "LinearTimeWarp.1"
    assert warp["time_scalar"] == 2.0
    assert warp["metadata"]["openscissors"]["rate"] == "2"


def _otio_doc(children: list, track_kind: str = "Video", **extra) -> str:
    document = {
        "OTIO_SCHEMA": "Timeline.1",
        "name": "hand",
        "global_start_time": {
            "OTIO_SCHEMA": "RationalTime.1",
            "rate": 24.0,
            "value": 0.0,
        },
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "children": [
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": "V1",
                    "kind": track_kind,
                    "children": children,
                }
            ],
            **{key: value for key, value in extra.items() if key == "markers"},
        },
        "metadata": {
            "openscissors": {
                "fps": extra.get("fps", "24"),
                **({"sequence": extra["sequence"]} if "sequence" in extra else {}),
            }
        },
    }
    return json.dumps(document)


def _rt(value: float, rate: float = 24.0) -> dict:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": rate, "value": value}


def _tr(start: float, duration: float, rate: float = 24.0) -> dict:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _rt(start, rate),
        "duration": _rt(duration, rate),
    }


def _clip(name: str, start: float, duration: float, rate: float = 24.0, **extra):
    clip = {
        "OTIO_SCHEMA": "Clip.1",
        "name": name,
        "source_range": _tr(start, duration, rate),
        "media_reference": {
            "OTIO_SCHEMA": "ExternalReference.1",
            "target_url": "file:///media/one.mov",
            "available_range": _tr(0.0, 240.0, rate),
        },
        "effects": [],
        "metadata": {},
    }
    clip.update(extra)
    return clip


def test_otio_fixture_import():
    transition = {
        "OTIO_SCHEMA": "Transition.1",
        "name": "wipe",
        "in_offset": _rt(2.0),
        "out_offset": _rt(2.0),
        "metadata": {"openscissors": {"kind": "wipe", "frames": 4}},
    }
    marker = {
        "OTIO_SCHEMA": "Marker.2",
        "name": "mark",
        "marked_range": _tr(30.0, 0.0),
        "metadata": {},
    }
    first = _clip(
        "one", 12.0, 24.0, effects=[{"OTIO_SCHEMA": "LinearTimeWarp.1", "time_scalar": 2.0}]
    )
    second = _clip("two", 6.0, 24.0)
    content = _otio_doc([first, transition, second], markers=[marker])
    project, report = import_otio(content)
    assert report["sequence"] == "hand"
    assert report["tracks"] == 1
    assert report["clips"] == 2
    assert report["markers"] == 1
    assert report["fps"] == "24"
    assert report["extension"] == {"present": False, "applied": False, "stale": False}
    seq = project.sequence("hand")
    assert seq.fps == Fraction(24)
    track = seq.tracks[0]
    assert (track.id, track.kind) == ("V1", "video")
    one, two = track.clips
    assert (one.id, one.span) == ("one", FrameRange(start=0, end=24))
    assert one.source_in == Fraction(1, 2)
    assert one.rate == 2
    assert (two.id, two.span) == ("two", FrameRange(start=24, end=48))
    assert two.source_in == Fraction(1, 4)
    assert two.rate == 1
    assert two.transition == Transition(kind="wipe", frames=4)
    assert [(m.id, m.at, m.text) for m in seq.markers] == [("mark", 30, "mark")]
    asset = project.asset("one")
    assert asset.path == "/media/one.mov"
    assert asset.duration == Fraction(10)
    assert asset.streams == ("video",)

    gap = {"OTIO_SCHEMA": "Gap.1", "source_range": _tr(0.0, 6.0)}
    gap_doc = json.loads(_otio_doc([first, gap, second], markers=[marker]))
    gap_doc["tracks"]["markers"] = [marker]
    project, report = import_otio(gap_doc)
    assert report["clips"] == 2
    assert [c.span for c in project.sequence("hand").tracks[0].clips] == [
        FrameRange(start=0, end=24),
        FrameRange(start=30, end=54),
    ]

    audio_doc = json.loads(_otio_doc([second], track_kind="Audio"))
    audio_doc["tracks"]["children"][0]["children"][0]["media_reference"][
        "media_metadata"
    ] = {}
    project, report = import_otio(audio_doc)
    assert report["tracks"] == 1
    assert project.sequence("hand").tracks[0].kind == "audio"
    assert report["fps"] == "24"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json", "Invalid OTIO JSON"),
        ('{"OTIO_SCHEMA":"Clip.1"}', "must be a Timeline.1"),
        (
            '{"OTIO_SCHEMA":"Timeline.1","tracks":[]}',
            "requires a Stack.1",
        ),
        (_otio_doc([], track_kind="Subtitle"), "Unsupported OTIO track kind"),
        (
            json.dumps(
                {
                    "OTIO_SCHEMA": "Timeline.1",
                    "tracks": {"OTIO_SCHEMA": "Stack.1", "children": {}},
                }
            ),
            "Stack children must be a list",
        ),
        (
            json.dumps(
                {
                    "OTIO_SCHEMA": "Timeline.1",
                    "tracks": {
                        "OTIO_SCHEMA": "Stack.1",
                        "children": [
                            {
                                "OTIO_SCHEMA": "Track.1",
                                "name": "V1",
                                "kind": "Video",
                                "children": "no",
                            }
                        ],
                    },
                }
            ),
            "Track children must be a list",
        ),
        (
            _otio_doc([{"OTIO_SCHEMA": "Effect.1"}]),
            "Unsupported OTIO track item schema",
        ),
        (
            _otio_doc([{"OTIO_SCHEMA": "Clip.1", "name": "c"}]),
            "Clip requires a source_range",
        ),
        (
            _otio_doc([{"OTIO_SCHEMA": "Gap.1", "name": "g"}]),
            "Gap requires a source_range",
        ),
        (
            _otio_doc(
                [
                    {
                        "OTIO_SCHEMA": "Transition.1",
                        "in_offset": _rt(2.0),
                        "out_offset": _rt(2.0),
                    }
                ]
            ),
            "transition must be followed by a clip",
        ),
        (
            _otio_doc(
                [
                    {
                        "OTIO_SCHEMA": "Transition.1",
                        "in_offset": _rt(2.0),
                        "out_offset": _rt(2.0),
                    },
                    _clip("one", 0.0, 12.0),
                ]
            ),
            "transition requires adjacent clips",
        ),
        (
            _otio_doc(
                [
                    _clip("one", 0.0, 12.0),
                    {
                        "OTIO_SCHEMA": "Transition.1",
                        "in_offset": _rt(2.0),
                        "out_offset": _rt(2.0),
                    },
                    {"OTIO_SCHEMA": "Gap.1", "source_range": _tr(0.0, 6.0)},
                    _clip("two", 0.0, 12.0),
                ]
            ),
            "transition cannot precede a Gap",
        ),
        (
            _otio_doc([], markers=[{"OTIO_SCHEMA": "Marker.2", "name": "bad"}]),
            "Marker requires marked_range",
        ),
        (
            _otio_doc([_clip("one", 0.0, 12.0)]).replace(
                '"value": 12.0', '"value": "bad"', 1
            ),
            "Invalid OTIO value",
        ),
    ],
)
def test_otio_rejects_invalid_fixtures(content, message):
    with pytest.raises(ValueError, match=message):
        import_otio(content)


def test_otio_extension_stale_and_invalid_payloads():
    exported = export_interchange(rich_project(), "otio")["content"]
    document = json.loads(exported)
    document["tracks"]["children"][0]["name"] = "Edited"
    project, report = import_otio(document)
    assert report["extension"]["present"] is True
    assert report["extension"]["applied"] is False
    assert report["extension"]["stale"] is True
    assert any("digest" in warning for warning in report["warnings"])
    assert project.sequences[0].cues == ()
    assert project.sequences[0].tracks[0].id == "Edited"

    bad_base64 = json.loads(exported)
    bad_base64["metadata"][OTIO_EXTENSION_KEY] = "not-base64!"
    with pytest.raises(ValueError, match="Invalid OpenScissors interchange extension"):
        import_otio(bad_base64)

    wrong_format = json.loads(exported)
    wrong_format["metadata"][OTIO_EXTENSION_KEY] = {"format": "other"}
    with pytest.raises(ValueError, match="Unsupported OpenScissors OTIO extension"):
        import_otio(wrong_format)

    encoded = json.loads(exported)
    encoded["metadata"][OTIO_EXTENSION_KEY] = base64.b64encode(
        b'{"format":"other"}'
    ).decode("ascii")
    with pytest.raises(ValueError, match="Unsupported OpenScissors interchange extension"):
        import_otio(encoded)


def test_export_wrappers_and_write_interchange(tmp_path):
    project = simple_project()
    assert export_edl(project)["format"] == "edl"
    assert export_fcpxml(project)["format"] == "fcpxml"
    assert export_otio(project)["format"] == "otio"
    for fmt, suffix in (("edl", ".edl"), ("fcpxml", ".fcpxml"), ("otio", ".json")):
        output = tmp_path / f"timeline{suffix}"
        losses = tmp_path / f"losses-{fmt}.json"
        result = write_interchange(
            project,
            fmt,
            output,
            loss_output=losses,
            name="Export Name",
        )
        assert result["output"] == str(output)
        assert result["loss_output"] == str(losses)
        assert "content" not in result
        exported = export_interchange(project, fmt, name="Export Name")
        assert output.read_text(encoding="utf8") == exported["content"]
        report = json.loads(losses.read_text(encoding="utf8"))
        assert report["format"] == LOSS_REPORT_FORMAT
        assert report["target"] == fmt
        assert report["sequence"] == "main"
        assert report["revision"] == 2
        assert report["source_output"] == str(output)
        assert report["count"] == exported["loss_count"]
        with pytest.raises(FileExistsError):
            write_interchange(project, fmt, output)
        overwritten = write_interchange(project, fmt, output, overwrite=True)
        assert overwritten["loss_count"] == exported["loss_count"]
    with pytest.raises(ValueError):
        export_interchange(project, "mov")
    with pytest.raises(ValueError):
        import_interchange("", "html")
    dir_output = tmp_path / "directory-output"
    dir_output.mkdir()
    with pytest.raises(FileExistsError):
        write_interchange(project, "edl", dir_output)
    with pytest.raises(IsADirectoryError):
        write_interchange(project, "edl", dir_output, overwrite=True)


def test_cli_helpers_roundtrip(tmp_path):
    project = rich_project()
    store_path = tmp_path / "project.osc.json"
    Store(store_path).create(project)
    store = Store(store_path)
    parser = argparse.ArgumentParser(prog="osc")
    commands = parser.add_subparsers(dest="command")
    add_commands(commands)

    edl_out = tmp_path / "out.edl"
    losses_out = tmp_path / "edl-losses.json"
    args = parser.parse_args(
        [
            "interchange",
            "export",
            "edl",
            str(edl_out),
            "--loss-report",
            str(losses_out),
        ]
    )
    result = execute(store, args)
    assert result["format"] == "edl"
    assert edl_out.is_file()
    assert json.loads(losses_out.read_text(encoding="utf8"))["sequence"] == "main"

    otio_out = tmp_path / "out.otio.json"
    args = parser.parse_args(["interchange", "export", "otio", str(otio_out)])
    execute(store, args)
    assert otio_out.is_file()

    imported_path = tmp_path / "imported.osc.json"
    args = parser.parse_args(
        [
            "interchange",
            "import",
            "otio",
            str(otio_out),
            str(imported_path),
        ]
    )
    imported_report = execute(store, args)
    assert imported_report["output"] == str(imported_path)
    assert imported_report["extension"]["applied"] is True
    loaded = Store(imported_path).load()
    assert loaded == project

    args = parser.parse_args(["interchange", "roundtrip", "fcpxml", "--range", "5", "25"])
    trip = execute(store, args)
    assert trip["equal"] is True
    assert trip["export"]["window"] == {"start": 5, "end": 25}

    args = parser.parse_args(["interchange", "export", "otio", str(otio_out)])
    with pytest.raises(FileExistsError):
        execute(store, args)
