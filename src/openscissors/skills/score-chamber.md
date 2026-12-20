---
name: score-chamber
kind: task
title: Chamber string trio
summary: Arrange violin, viola and cello as independent players with clear phrasing, bow changes and register.
tags: [scoring, chamber, violin, viola, cello]
---
# Chamber string trio

Choose a scene with a change of perspective. Mark the handoff between
subjects, a breath before the answer and the final resting point. Listen
for a musical line that can pass between players.

```sh
openscissors scoring style chamber --bars 8 --out cue
```

Start at 108 BPM. Solo each line of a working copy of `cue/cue.mid`.
Check the lowest open strings in concert pitch, G3 for violin, C3 for
viola and C2 for cello. Keep only intentional double stops. Try moving
the violin's last two notes into the viola's comfortable register at the
handoff and let the cello sustain through it.

Group connected notes into plausible bows. Leave a small release before
a repeated attack and shape the phrase toward its destination. Verify
the actual patch response before adding expression controllers or key
switches. A synthesized patch may approximate a bow change only through
timing and note length.

Under dialogue, compare the full trio with viola and cello alone. Check
intonation, release clicks and exposed vibrato in the gaps. If the line
sounds mechanical, vary phrase lengths before adding timing scatter.
Keep the original `cue/cue.wav`, score and performance JSON and save the
revised MIDI and bounce as a second take.
