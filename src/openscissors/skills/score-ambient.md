---
name: score-ambient
kind: task
title: Ambient space and sustained motion
summary: Use a sustained pad and sparse harp to follow long camera moves, quiet interiors and transitions.
tags: [scoring, ambient, harp, pad, atmosphere]
---
# Ambient space and sustained motion

Mark the start of movement, the moment the space opens and the first sound
that needs silence afterward. Keep a separate location track. Wind, rain
or room tone can carry a shot without a musical accent.

```sh
openscissors scoring style ambient --bars 8 --out cue
```

At 60 BPM each quarter lasts one second. In a copy of `cue/cue.mid`, carry
a common pad tone through two adjacent shots and change one inner voice as
the space opens. Keep one exposed harp attack for the visual detail.
Measure the audible swell in the bounce before moving a note onset to match
a frame. Slow attacks can peak well after the MIDI event.

Under narration, remove sustained notes that obscure the speaking register.
Try a slow gain curve over the sentence. If the pad swells between every
word, bridge the short gaps and lengthen the release. Listen through the
last decay into the following scene.

Compare a harp-free version against the original ambience alone. If the
tail overruns a hard stop, release the pad sooner and retain its natural
decay. Keep `cue/cue.wav` and its score and performance JSON available
while auditioning the new bounce.
