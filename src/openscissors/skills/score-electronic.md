---
name: score-electronic
kind: task
title: Electronic pulse and precision cuts
summary: Fit a synth lead, bass and drum pattern to motion graphics, product reveals or a compact rhythmic edit.
tags: [scoring, electronic, synth, bass, sync]
---
# Electronic pulse and precision cuts

Select the main visual lock and the last moment speech must stay clear.
Count the beats available before the lock. For a fixed 4/4 phrase, divide
240 times the number of bars by the available seconds to estimate BPM.
If rounding misses the frame, move the pickup or use the score tempo map.

```sh
openscissors scoring style electronic --bars 8 --out cue
```

At 124 BPM eight bars run about 15.48 seconds. For exactly 16 seconds of
musical time, compare `--bpm 120 --out cue-120` with the same seed.
Check any release tail separately. Convert absolute beat positions to
frames once to avoid accumulated rounding errors.

Edit a copy of `cue/cue.mid`. Gate the bass before the decisive kick and
leave a half-beat opening for the visual lock. Test the landing with the
lead delayed one beat. If a UI click and hi-hat collide, keep the clearer
transient. Check bass and kick in mono.

During narration, drop every second lead answer and restore the full
pattern on the next phrase. If the cuts feel over-scored, mute alternate
fills and keep one accent per scene. Preserve the original `cue/cue.wav`
and JSON records and bounce each alternative into its own folder.
