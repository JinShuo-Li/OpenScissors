"""Tests for workstation edits, performance transforms and composition candidates."""

from __future__ import annotations

from fractions import Fraction

import pytest

from openscissors.scoring import compose
from openscissors.scoring.clock import MeterMap, TempoMap
from openscissors.scoring.models import (
    Chord,
    KeySignature,
    Note,
    NotePerformance,
    Performance,
    PerformancePhrase,
    Pitch,
    Score,
    Section,
    Transposition,
    Tuplet,
    Vibrato,
    Voice,
    score_digest,
)
from openscissors.scoring.performance import (
    apply_groove,
    builtin_groove_templates,
    generate_performance,
    humanize_performance,
    performance_summary,
    quantize_performance,
    quantize_score,
    swing_performance,
)
from openscissors.scoring.session import (
    add_chord,
    add_hand_played_phrase,
    add_rest,
    convert_to_rest,
    create_document,
    delete_notes,
    edit_rest,
    insert_note,
    insert_tuplet,
    mark_dissonance,
    pitch_concert_written,
    redo,
    regenerate_performance,
    remove_rest,
    selection_for_view,
    set_loop,
    set_meter,
    set_pickup,
    set_selection,
    set_tempo,
    set_transport,
    set_view,
    start_playback,
    stop_playback,
    transpose_selection,
    tuplet_positions,
    undo,
    update_chord,
    update_note,
)

VIEWS = (
    "arrangement",
    "piano_roll",
    "drum_sequencer",
    "staff",
    "chord_lane",
    "controller_lane",
)


def _sample_score() -> Score:
    return Score(
        id="workstation-score",
        title="Workstation",
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="n1", onset=0, duration=1, pitch=Pitch.parse("C4")),
                    Note(id="r1", onset=1, duration=1, is_rest=True),
                    Note(id="n2", onset=2, duration=1, pitch=Pitch.parse("E4")),
                    Note(id="n3", onset=3, duration=1, pitch=Pitch.parse("G4")),
                    Note(
                        id="n4",
                        onset=4,
                        duration=1,
                        pitch=Pitch.parse("A4"),
                        dissonance=True,
                    ),
                    Note(id="r2", onset=5, duration=1, is_rest=True),
                ),
            ),
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(Note(id="v1", onset=4, duration=2, pitch=Pitch.parse("D5")),),
            ),
        ),
    )


def test_shared_workstation_views_transport_undo_and_edits() -> None:
    score = _sample_score()
    performance = generate_performance(score, seed=4)
    doc = create_document(score, performance)
    assert doc.revision == 0
    # Selection is shared across all six views.
    for view in VIEWS:
        doc = set_view(doc, view)
        assert doc.selection.view == view
    doc = set_selection(
        doc,
        view="piano_roll",
        bars=(2,),
        voices=("piano",),
        notes=("n4",),
        concert_pitch=True,
        cursor=Fraction(4),
    )
    view_rows = {view: selection_for_view(doc, view) for view in VIEWS}
    note_sets = {
        view: [row["id"] for row in payload["notes"]] for view, payload in view_rows.items()
    }
    for view in VIEWS:
        assert note_sets[view] == note_sets["piano_roll"]
        assert view_rows[view]["selection"] == view_rows["piano_roll"]["selection"]
        assert view_rows[view]["transport"] == view_rows["piano_roll"]["transport"]
    assert "n4" in note_sets["piano_roll"]
    # Drum sequencer derives steps from the same bars and voices.
    assert view_rows["drum_sequencer"]["drum_steps"]
    assert view_rows["drum_sequencer"]["drum_steps"][0]["hits"][0]["id"] == "n4"
    # Transport operations share state with selection cursor.
    doc = set_loop(doc, Fraction(0), Fraction(4))
    doc = start_playback(doc, at=Fraction(2))
    assert doc.transport.playing is True
    assert doc.transport.playhead == Fraction(2)
    assert doc.selection.cursor == Fraction(2)
    doc = stop_playback(doc, return_to=Fraction(0))
    assert doc.transport.playing is False
    assert doc.transport.playhead == Fraction(0)
    with pytest.raises(ValueError):
        set_loop(doc, Fraction(1), None)
    with pytest.raises(ValueError):
        set_transport(doc, unknown_field=1)
    # Edits create undo revisions and redo restores them.
    before = doc
    doc = insert_note(
        doc,
        "piano",
        Note(id="n-new", onset=Fraction(1), duration=Fraction(1), pitch=Pitch.parse("B4")),
    )
    assert doc.revision == before.revision + 1
    assert doc.score.note("n-new")[1].pitch is not None
    assert "n-new" in doc.selection.notes
    reverted = undo(doc)
    with pytest.raises(ValueError):
        reverted.score.note("n-new")
    redone = redo(reverted)
    assert redone.score.note("n-new")[0].id == "piano"
    # Update, transpose, rest editing and dissonance marks all undo cleanly.
    doc = update_note(doc, "n-new", velocity=101, articulations=("accent",))
    assert doc.score.note("n-new")[1].velocity == 101
    doc = set_selection(doc, bars=(), voices=("piano",), notes=("n-new",))
    doc = transpose_selection(doc, 2)
    assert doc.score.note("n-new")[1].pitch.midi == 73  # B4 + 2 semitones
    # transpose selected notes in bar 2; rest r2 remains a rest.
    doc = set_selection(doc, bars=(2,), voices=("piano",), notes=())
    doc = transpose_selection(doc, 1)
    assert doc.score.note("r2")[1].is_rest is True
    assert doc.score.note("n4")[1].pitch.midi == 72  # A4 + 2 (earlier selection) + 1
    assert doc.score.note("v1")[1].pitch.midi == 74  # unselected voice unchanged
    doc = add_rest(doc, "piano", rest_id="rest-new", onset=Fraction(6), duration=Fraction(1))
    assert doc.score.note("rest-new")[1].is_rest is True
    doc = edit_rest(doc, "rest-new", onset=Fraction(6), duration=Fraction(1, 2))
    assert doc.score.note("rest-new")[1].duration == Fraction(1, 2)
    doc = remove_rest(doc, "rest-new")
    with pytest.raises(ValueError):
        doc.score.note("rest-new")
    doc = convert_to_rest(doc, "n3")
    assert doc.score.note("n3")[1].is_rest is True
    doc = mark_dissonance(doc, ["n1"], dissonance=True)
    assert doc.score.note("n1")[1].dissonance is True
    doc = mark_dissonance(doc, ["n1"], dissonance=False)
    assert doc.score.note("n1")[1].dissonance is False
    removed = delete_notes(doc, ["n2"])
    with pytest.raises(ValueError):
        removed.score.note("n2")
    assert all(item.note_id != "n2" for item in removed.performance.notes)
    with pytest.raises(ValueError):
        insert_note(doc, "piano", Note(id="n1", onset=0, duration=1, pitch=Pitch.parse("C4")))
    # Pure selection and view changes do not create undo revisions.
    revision = doc.revision
    moved = set_selection(doc, cursor=Fraction(3))
    assert moved.revision == revision


def test_concert_written_pitch_tuplets_tempo_meter_and_pickup() -> None:
    score = _sample_score()
    transposed = score.model_copy(
        update={
            "voices": (
                score.voices[0].model_copy(
                    update={"transposition": Transposition(semitones=2)}
                ),
                score.voices[1],
            )
        }
    )
    voice = transposed.voices[0]
    assert voice.transposition.written_midi(60) == 62
    assert voice.transposition.concert_midi(62) == 60
    info = pitch_concert_written(voice, Pitch.parse("C4"), concert=False)
    assert info["concert_midi"] == 60
    assert info["written_midi"] == 62
    assert info["display_pitch"] == "D4"
    concert = pitch_concert_written(voice, Pitch.parse("C4"), concert=True)
    assert concert["display_pitch"] == "C4"
    doc = create_document(transposed)
    doc = set_selection(doc, notes=("n1",), bars=(), voices=("piano",), concert_pitch=False)
    row = next(item for item in selection_for_view(doc, "staff")["notes"] if item["id"] == "n1")
    assert row["display_midi"] == 62
    assert row["display_pitch"] == "D4"
    assert row["midi"] == 60
    # Tuplets are exact rational positions and carry their ratio metadata.
    positions = tuplet_positions(Fraction(0), Fraction(1), 3, 2)
    assert [item[0] for item in positions] == [Fraction(0), Fraction(2, 3), Fraction(4, 3)]
    assert all(item[1] == Fraction(2, 3) for item in positions)
    doc = insert_tuplet(
        doc,
        "violin",
        start=Fraction(6),
        base_duration=Fraction(1),
        actual=3,
        normal=2,
        pitches=(Pitch.parse("C5"), Pitch.parse("D5"), Pitch.parse("E5")),
    )
    triplet = [note for note in doc.score.voice("violin").notes if note.tuplet]
    assert len(triplet) == 3
    assert all(item.tuplet == Tuplet(actual=3, normal=2, group=triplet[0].tuplet.group) for item in triplet)
    # Tempo, meter and pickup changes are undoable document edits.
    doc = set_tempo(doc, Fraction(4), Fraction(90))
    assert [event.bpm for event in doc.score.tempo.events] == [Fraction(120), Fraction(90)]
    doc = set_meter(doc, Fraction(0), 3, 4)
    assert doc.score.meter.changes[0].numerator == 3
    pickup_before = doc.score.length
    doc = set_pickup(doc, Fraction(1, 2), rewrite=True)
    assert doc.score.meter.pickup == Fraction(1, 2)
    assert doc.score.length == pickup_before + Fraction(1, 2)
    assert doc.score.note("n1")[1].onset == Fraction(1, 2)
    restored = undo(doc)
    assert restored.score.meter.pickup == 0
    # Chords are shared between arrangement and chord lane.
    restored = add_chord(restored, Chord(id="ch1", at=0, duration=4, root=0, quality="maj"))
    restored = update_chord(restored, "ch1", quality="maj7")
    assert restored.score.chord("ch1").quality == "maj7"
    assert set_selection(restored, bars=(1,), chords=("ch1",)) is not None


def test_regenerate_preserves_hand_played_manual_rests_and_dissonance() -> None:
    score = Score(
        id="regen-score",
        title="Regen",
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=(
                    Note(id="b1", onset=0, duration=1, pitch=Pitch.parse("C4")),
                    Note(id="r1", onset=1, duration=1, is_rest=True),
                    Note(id="b2", onset=2, duration=1, pitch=Pitch.parse("E4")),
                    Note(id="h1", onset=4, duration=1, pitch=Pitch.parse("G4")),
                    Note(
                        id="m1",
                        onset=5,
                        duration=1,
                        pitch=Pitch.parse("A4"),
                        dissonance=True,
                    ),
                    Note(id="a1", onset=6, duration=1, pitch=Pitch.parse("B4")),
                    Note(id="r2", onset=7, duration=1, is_rest=True),
                ),
            ),
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(Note(id="v1", onset=4, duration=2, pitch=Pitch.parse("D5")),),
            ),
        ),
    )
    h1_perf = NotePerformance(note_id="h1", timing_offset=Fraction(1, 50), velocity=90)
    manual_vibrato = Vibrato(depth_cents=22, rate_hz=6.0, manual=True)
    m1_perf = NotePerformance(
        note_id="m1",
        timing_offset=Fraction(-1, 100),
        duration_ratio=1.05,
        velocity=101,
        manual_timing=True,
        manual_duration=True,
        manual_velocity=True,
        vibrato=manual_vibrato,
        manual_vibrato=True,
    )
    b2_perf = NotePerformance(
        note_id="b2",
        timing_offset=Fraction(-1, 80),
        velocity=77,
        manual_timing=True,
    )
    v1_perf = NotePerformance(note_id="v1", timing_offset=Fraction(1, 20), velocity=88)
    performance = Performance(
        id="perf-regen",
        score_id=score.id,
        notes=(h1_perf, m1_perf, b2_perf, v1_perf),
        phrases=(
            PerformancePhrase(
                id="hand-phrase",
                voice="piano",
                start=Fraction(4),
                end=Fraction(5),
                hand_played=True,
                label="Recorded hand take",
            ),
        ),
    )
    original_digest = score_digest(score)
    first = regenerate_performance(
        score,
        performance,
        bars=(2,),
        voices=("piano",),
        seed=17,
        timing=0.05,
        velocity=0.1,
        duration=0.03,
    )
    second = regenerate_performance(
        score,
        performance,
        bars=(2,),
        voices=("piano",),
        seed=17,
        timing=0.05,
        velocity=0.1,
        duration=0.03,
    )
    assert first == second
    assert score_digest(score) == original_digest
    by_id = first.note_map()
    # Hand-played phrase record is untouched even though not manually flagged.
    assert by_id["h1"] == h1_perf
    # Manual timing, velocity, duration and manual vibrato survive regeneration.
    assert by_id["m1"] == m1_perf
    assert by_id["m1"].vibrato == manual_vibrato
    # Unselected bars and voices are untouched.
    assert by_id["b2"] == b2_perf
    assert by_id["v1"] == v1_perf
    # Selected auto note is regenerated deterministically and differs from silence.
    generated = by_id["a1"]
    assert generated.timing_offset != 0 or generated.velocity is not None
    assert "r2" not in by_id
    # The score itself, rests and intentional dissonance are unchanged.
    assert score.voice("piano").notes[4].dissonance is True
    assert score.voice("piano").notes[-1].is_rest is True
    third = regenerate_performance(
        score,
        performance,
        bars=(2,),
        voices=("piano",),
        seed=99,
        timing=0.05,
        velocity=0.1,
        duration=0.03,
    )
    assert third.note_map()["m1"] == m1_perf
    assert third.note_map()["h1"] == h1_perf
    assert third.note_map()["a1"] != generated
    # Hand-played phrase helpers are strict and deterministic.
    with_phrase = add_hand_played_phrase(
        performance,
        phrase_id="phrase-extra",
        voice="violin",
        start=Fraction(4),
        end=Fraction(6),
        label="Violin overdub",
    )
    assert any(phrase.id == "phrase-extra" for phrase in with_phrase.phrases)
    with pytest.raises(ValueError):
        add_hand_played_phrase(
            with_phrase,
            phrase_id="phrase-extra",
            voice="violin",
            start=0,
            end=1,
        )


def _groove_score() -> Score:
    notes = []
    for index in range(8):
        notes.append(
            Note(
                id=f"g{index + 1}",
                onset=Fraction(index, 2),
                duration=Fraction(1, 2),
                pitch=Pitch.parse("C4" if index % 2 == 0 else "E4"),
                velocity=80,
            )
        )
    return Score(
        id="groove-score",
        title="Groove",
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(8),
        voices=(
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=tuple(notes),
            ),
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(Note(id="vs", onset=0, duration=4, pitch=Pitch.parse("A4")),),
            ),
        ),
    )


def test_performance_generation_humanize_swing_groove_and_quantize() -> None:
    score = _groove_score()
    first = generate_performance(
        score,
        seed=11,
        timing=Fraction(1, 100),
        velocity=0.04,
        duration=0.02,
        vibrato_voices=("violin",),
        vibrato_depth_cents=12,
        expression=True,
        pedal=True,
        tuning=True,
    )
    second = generate_performance(
        score,
        seed=11,
        timing=Fraction(1, 100),
        velocity=0.04,
        duration=0.02,
        vibrato_voices=("violin",),
        vibrato_depth_cents=12,
        expression=True,
        pedal=True,
        tuning=True,
    )
    assert first == second
    assert first.pedal
    assert first.tunings
    assert first.controllers
    violin_perf = first.note_map()["vs"]
    assert violin_perf.vibrato is not None
    assert 8 <= violin_perf.vibrato.depth_cents <= 16
    assert violin_perf.vibrato.rate_hz > 0
    assert score.voice("violin") is not None
    different = generate_performance(score, seed=12, timing=Fraction(1, 100), velocity=0.04)
    assert different.note_map()["g1"] != first.note_map()["g1"]
    summary = performance_summary(score, first)
    assert summary["note_performances"] == len(first.notes)
    assert summary["pedal_events"] == len(first.pedal)
    assert summary["controllers"] == len(first.controllers)
    # Manual overrides and hand-played notes survive humanize, swing, groove and quantize.
    manual = NotePerformance(
        note_id="g1",
        timing_offset=Fraction(-1, 30),
        velocity=111,
        manual_timing=True,
        manual_velocity=True,
        manual_duration=True,
    )
    hand = PerformancePhrase(
        id="hand-2", voice="piano", start=Fraction(1, 2), end=Fraction(1), hand_played=True
    )
    protected = first.model_copy(
        update={
            "notes": (manual, *[item for item in first.notes if item.note_id != "g1"]),
            "phrases": (*first.phrases, hand),
        }
    )
    humanized = humanize_performance(
        score, protected, seed=3, timing=Fraction(1, 50), velocity=0.08, bars=(1,)
    )
    humanized_again = humanize_performance(
        score, protected, seed=3, timing=Fraction(1, 50), velocity=0.08, bars=(1,)
    )
    assert humanized == humanized_again
    assert humanized.note_map()["g1"] == manual
    hand_note = humanized.note_map()["g2"]  # onset 1/2 lies in hand phrase
    original_hand = protected.note_map()["g2"]
    assert hand_note == original_hand
    assert humanized.note_map()["g3"] != protected.note_map()["g3"]
    swung = swing_performance(score, protected, amount=0.66, subdivision=Fraction(1, 2))
    swung_again = swing_performance(score, protected, amount=0.66, subdivision=Fraction(1, 2))
    assert swung == swung_again
    assert swung.note_map()["g1"] == manual
    assert swung.note_map()["g2"].timing_offset > 0
    with pytest.raises(ValueError):
        swing_performance(score, protected, amount=0.9)
    templates = builtin_groove_templates()
    assert templates
    template_id = sorted(templates)[0]
    grooved = apply_groove(score, protected, template_id, strength=0.5)
    grooved_again = apply_groove(score, protected, template_id, strength=0.5)
    assert grooved == grooved_again
    assert grooved.note_map()["g1"] == manual
    with pytest.raises(ValueError):
        apply_groove(score, protected, template_id, strength=1.5)
    quantized = quantize_performance(
        score, humanized, grid=Fraction(1, 4), strength=Fraction(1), bars=(1,)
    )
    quantized_again = quantize_performance(
        score, humanized, grid=Fraction(1, 4), strength=Fraction(1), bars=(1,)
    )
    assert quantized == quantized_again
    assert quantized.note_map()["g1"] == manual
    # Quantized auto onset + timing offset lies on the quarter grid.
    for note in score.voice("piano").notes[1:]:
        if note.onset < Fraction(1) and note.id != "g2":
            perf = quantized.note_map()[note.id]
            assert ((note.onset + perf.timing_offset) / Fraction(1, 4)).denominator == 1
    with pytest.raises(ValueError):
        quantize_performance(score, protected, grid=0)
    q_score = quantize_score(
        score,
        grid=Fraction(1, 4),
        strength=Fraction(1),
        bars=(1,),
        voices=("piano",),
    )
    q_score_again = quantize_score(
        score,
        grid=Fraction(1, 4),
        strength=Fraction(1),
        bars=(1,),
        voices=("piano",),
    )
    assert q_score == q_score_again
    for note in q_score.voice("piano").notes:
        if not note.is_rest:
            assert (note.onset / Fraction(1, 4)).denominator == 1
    assert q_score.voice("violin").notes == score.voice("violin").notes
    # Rests and flagged dissonance in a score survive quantize_score.
    with_rest = _sample_score()
    quantized_rest = quantize_score(
        with_rest, grid=Fraction(1, 4), strength=Fraction(1), voices=("piano",)
    )
    rest_ids = {
        note.id for note in with_rest.voice("piano").notes if note.is_rest
    }
    assert rest_ids == {
        note.id for note in quantized_rest.voice("piano").notes if note.is_rest
    }
    assert quantized_rest.note("n4")[1].dissonance is True


def _composition_score() -> Score:
    return Score(
        id="compose-score",
        title="Composition",
        key=KeySignature(tonic=0),
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(16),
        voices=(
            Voice(
                id="melody",
                instrument="osc.piano",
                notes=(
                    Note(id="m1", onset=0, duration=1, pitch=Pitch.parse("C5")),
                    Note(id="m2", onset=1, duration=1, pitch=Pitch.parse("E5")),
                    Note(id="m3", onset=2, duration=1, pitch=Pitch.parse("G5")),
                    Note(id="m4", onset=3, duration=1, pitch=Pitch.parse("C6")),
                    Note(id="m5", onset=4, duration=2, pitch=Pitch.parse("A4")),
                    Note(id="m6", onset=6, duration=2, pitch=Pitch.parse("F4")),
                    Note(id="m7", onset=8, duration=4, pitch=Pitch.parse("G4")),
                    Note(id="m8", onset=12, duration=4, pitch=Pitch.parse("C4")),
                ),
            ),
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(
                    Note(id="v1", onset=0, duration=4, pitch=Pitch.parse("E4")),
                    Note(id="v2", onset=4, duration=4, pitch=Pitch.parse("F4")),
                    Note(id="v3", onset=8, duration=8, pitch=Pitch.parse("D4")),
                ),
            ),
        ),
        chords=(
            Chord(id="c1", at=0, duration=4, root=0, quality="maj"),
            Chord(id="c2", at=4, duration=4, root=5, quality="maj"),
            Chord(id="c3", at=8, duration=4, root=7, quality="dom7"),
            Chord(id="c4", at=12, duration=4, root=0, quality="maj"),
        ),
        sections=(
            Section(id="first", start_bar=1, end_bar=3),
            Section(id="second", start_bar=3, end_bar=5),
        ),
    )


def test_spot_hits_and_advisory_hints_cover_all_categories() -> None:
    clock_spot = compose.spot_hits(
        __import__("openscissors.scoring.clock", fromlist=["MusicalClock"]).MusicalClock(
            meter=MeterMap(),
            tempo=TempoMap(),
        ),
        [
            {"id": "cut", "frame": 492, "label": "Picture cut"},
            {"id": "musical", "position": Fraction(32), "label": "Bar 9"},
            {"id": "seconds", "seconds": Fraction(164, 10), "label": "16.4s"},
        ],
    )
    assert clock_spot["hit_count"] == 3
    cut_hit = clock_spot["hits"][0]
    assert cut_hit["target_frame"] == 492
    assert cut_hit["target_sample"] == 787200
    assert cut_hit["target_seconds"] == "82/5"
    assert [option["kind"] for option in cut_hit["options"]] == [
        "exact",
        "previous_downbeat",
        "next_downbeat",
        "nearest_beat",
    ]
    assert all("offset_samples" in option for option in cut_hit["options"])
    hint_score = Score(
        id="hint-score",
        meter=MeterMap(),
        tempo=TempoMap(),
        length=Fraction(16),
        voices=(
            Voice(
                id="flute",
                instrument="osc.flute",
                notes=(
                    Note(id="fl-low", onset=0, duration=1, pitch=Pitch.parse("C3")),
                    Note(id="fl-a", onset=1, duration=5, pitch=Pitch.parse("G5")),
                    Note(id="fl-b", onset=6, duration=4, pitch=Pitch.parse("A5")),
                ),
            ),
            Voice(
                id="violin",
                instrument="osc.violin",
                notes=(
                    Note(id="vn-1", onset=0, duration=1, pitch=Pitch.parse("C5")),
                    Note(id="vn-long", onset=1, duration=9, pitch=Pitch.parse("D5")),
                ),
            ),
            Voice(
                id="piano",
                instrument="osc.piano",
                notes=tuple(
                    Note(
                        id=f"pn-{index}",
                        onset=Fraction(index, 4),
                        duration=Fraction(1, 4),
                        pitch=Pitch.parse("C4" if index % 2 == 0 else "C6"),
                    )
                    for index in range(10)
                ),
            ),
        ),
    )
    hints = compose.composition_hints(hint_score)
    kinds = {hint.kind for hint in hints}
    assert {"range", "voice-leading", "breath", "bowing", "density"} <= kinds
    assert any(hint.kind == "range" and hint.note_id == "fl-low" for hint in hints)
    filtered = compose.composition_hints(
        hint_score, include_range=False, include_breath=False, include_bowing=False
    )
    assert "range" not in {hint.kind for hint in filtered}
    assert "breath" not in {hint.kind for hint in filtered}
    assert "bowing" not in {hint.kind for hint in filtered}


def test_composition_candidates_are_editable_distinct_and_hinted() -> None:
    score = _composition_score()
    original_digest = score_digest(score)
    motif = compose.capture_motif(
        score, "melody", Fraction(0), Fraction(4), motif_id="motif-a", name="Head"
    )
    assert motif.length == Fraction(4)
    assert len(motif.notes) == 4
    with_motif = compose.add_motif(score, motif)
    assert with_motif.motif("motif-a").name == "Head"
    with pytest.raises(ValueError):
        compose.add_motif(with_motif, motif)
    candidates = [
        *compose.develop_motif(with_motif, "motif-a", count=3),
        *compose.reharmonize(score, count=3),
        *compose.voice_chords(score, count=3),
        *compose.write_counterline(score, source_voice_id="melody", count=3, instrument="osc.cello"),
        *compose.orchestrate(score, count=3),
        *compose.fit_ending(score, target_seconds=Fraction(6)),
    ]
    ids = [candidate.id for candidate in candidates]
    assert len(ids) == len(set(ids))
    for candidate in candidates:
        assert candidate.hints, candidate.id
        assert candidate.operations, candidate.id
        materialized = compose.materialize_candidate(candidate)
        assert isinstance(materialized, Score)
        summary = compose.candidate_summary(candidate)
        assert summary["editable"] is True
        assert summary["score_id"] == candidate.score.id
        assert "hints" in summary
        assert materialized.model_dump(mode="json") == candidate.score.model_dump(mode="json")
    assert score_digest(score) == original_digest
    # Families have the expected shape.
    developed = compose.develop_motif(with_motif, "motif-a", count=3)
    assert [c.kind for c in developed] == ["motif", "motif", "motif"]
    assert all(any(hint.kind == "structure" for hint in c.hints) for c in developed)
    assert len({tuple(sorted((n.onset, n.pitch.midi) for n in c.score.voice(c.score.voices[-1].id).notes)) for c in developed}) == 3
    reharm = compose.reharmonize(score, count=3)
    assert all(c.kind == "reharmonization" for c in reharm)
    assert len({tuple(c.score.chords) for c in reharm}) == 3
    voicings = compose.voice_chords(score, count=3)
    assert all(c.kind == "voicing" for c in voicings)
    assert all(len(c.score.voices) == 3 for c in voicings)
    counter = compose.write_counterline(
        score, source_voice_id="melody", count=3, instrument="osc.cello"
    )
    assert all(c.kind == "counterline" for c in counter)
    assert all(any(v.instrument == "osc.cello" for v in c.score.voices) for c in counter)
    orchestrated = compose.orchestrate(score, count=3)
    assert all(c.kind == "orchestration" for c in orchestrated)
    assert any(len(c.score.voices) > 2 for c in orchestrated)
    ending = compose.fit_ending(score, target_seconds=Fraction(6))
    assert ending
    assert all(c.kind == "ending" for c in ending)
    assert any(c.score.length == Fraction(12) for c in ending)
    assert all(score.meter.bar_for_position(0) == 1 for score in (c.score for c in candidates))


def test_compose_fresh_id_normalizes_empty_base_before_collision() -> None:
    used: set[str] = set()
    assert compose._fresh_id("", used) == "item"
    assert compose._fresh_id("", used) == "item.2"
    assert compose._fresh_id("", used) == "item.3"
    assert used == {"item", "item.2", "item.3"}
