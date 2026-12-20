---
name: score-documentary
kind: task
title: Documentary piano and harp
summary: Spot a restrained acoustic motif around an interview, a location reveal or an observational sequence.
tags: [scoring, documentary, piano, harp, narration]
---
# Documentary piano and harp

Listen to the cut with only dialogue and location sound. Mark the sentence
that changes the story and one image that deserves an answer. Leave room
for any useful sound on that cut, such as a door closing or an oar entering
water. If the speaker carries the moment alone, try silence first.

```sh
openscissors scoring style documentary --bars 8 --out cue
```

At 76 BPM the piano and harp have about 25.3 seconds for eight bars of 4/4
before any tail. Place the first clear piano attack after the opening phrase.
In a copy of `cue/cue.mid`, keep a two- or three-note question and move its
harp answer into the next breath. Try the same contour an octave higher at
the location reveal. Keep the bass change even if the camera cuts early.

Check speech at low playback level. Remove a competing harp attack before
lowering the entire cue. Apply `audio.duck` to the music only if words still
disappear. Keep the original room tone continuous.

For a closer interview, compare a piano-only pass. If the ending overruns,
remove an interior repetition and keep the final decay. Save the revised
MIDI and bounce separately. The original `cue/score.json`,
`cue/performance.json` and `cue/cue.wav` remain the recovery point.
