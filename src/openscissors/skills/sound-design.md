---
name: sound-design
kind: task
title: Spot an effect against a picture cut
summary: Layer synthetic stereo effects and atmosphere, check transients and leave space for speech.
tags: [sfx, ambience, timing, sound]
---
# Spot an effect against a picture cut

Play the scene with dialogue and location sound first. Mark the physical event
and decide which sound belongs to the world of the film. Keep a useful live
sound when available. Save effects on a separate audio track.

Run `openscissors scoring palette` and inspect the effect descriptions.
For a 30 fps pass at frame 300, render a 0.6 second whoosh and place its
start at frame 291 so its middle crosses the cut. For an impact align the
attack instead. For a riser align the end. Audition a quieter version and
silence alongside the first pass.

```sh
openscissors scoring sfx whoosh --seconds 0.6 --seed 7 --out pass.wav
openscissors scoring sfx wind --seconds 12 --seed 2 --out air.wav
```

Use a room, rain or wind bed across cuts only when it fits the setting. Change
the seed between adjacent segments and crossfade the edges. Check stereo and
mono playback, low-end buildup, clipped tails and consonants under the effect.
If a transition feels late, move the point of maximum energy before adding
gain. Remove a competing layer before compressing the master.
