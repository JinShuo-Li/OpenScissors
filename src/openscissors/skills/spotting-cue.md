---
name: spotting-cue
kind: task
title: Spotting a musical cue to picture
summary: Bind score events, tempo/meter anchors and performance timing to picture cuts with rational time, candidate reflows and preserved musical protections.
tags: [scoring, cue, tempo, meter, time-mapping]
---
# Spotting a cue to picture

1. Keep three linked representations: score (sections, motifs, chords, voices,
   pitches, rests, ties, dynamics, repeats), performance (timing offsets,
   velocity, articulations, controllers, pedal, tuning, bends, seeded variation)
   and render plan (instruments, sample-timed events, processing, buses).
2. Store picture events in the existing rational frame timeline and musical
   positions in rational quarter notes. Map bars through the meter map, then
   integrate the tempo map to obtain time; convert to frames/samples only at
   output boundaries with documented rounding. Distinguish observed beats in a
   recording from authored score beats.
3. Store each lock as picture time, musical position or an explicit link.
   When a cut moves, compute candidate reflows (tempo change vs rewriting the
   pickup vs trimming a phrase) and show conflicting anchors before applying.
   The editor may leave a conflict unresolved.
4. Preserve melodic/dynamic marks, manual animation curves, register and
   microphone timing. Regenerate only selected bars/voices; keep stable IDs so
   hand-played phrases survive arrangement changes.
5. Verify bar/frame/sample boundaries at the declared fps/rate (for example
   bar 9 of 16 bars at 4/4, 120 BPM, 30 fps, 48 kHz starts at frame 480 and
   sample 768000), including pickup, 7/8, 30000/1001 fps and sustained pedal
   cases.

Fallback: if an instrument/articulation is unavailable, flag it, audition a
substitute and freeze the rendered stem; never pretend exact regeneration is
possible without the dependency.
