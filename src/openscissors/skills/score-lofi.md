---
name: score-lofi
kind: task
title: Lo-fi groove for everyday scenes
summary: Build an unhurried electric piano, bass and drum pocket for a short montage or conversational bed.
tags: [scoring, lofi, groove, electric-piano, drums]
---
# Lo-fi groove for everyday scenes

Choose a repeating physical action such as footsteps or page turns. Mark
the first repetition and the break in the pattern. Let secondary cuts float
across the beat. Keep the original sound if it already carries the rhythm.

```sh
openscissors scoring style lofi --bars 8 --out cue
```

Start at 82 BPM. In a copy of `cue/cue.mid`, audition a two-bar drum and
bass loop. Keep the kick and principal bass attacks together. Try delaying
alternate offbeat hats by 15–25 ms, accounting for timing already in the
performance. Reduce the velocity of the answering taps. Listen to the whole
phrase before adding any further swing.

Drop an electric piano chord at the break in the action. Under speech,
shorten upper chord tones that ring into the next word. If the groove
vanishes when the music ducks, keep the bass pulse and automate the keys
separately. Check the loop seam for a clipped pickup or a hanging note.

For a lighter version, mute the hats for the first four bars and restore
them when movement resumes. If timing becomes unstable, restore the original
MIDI and change velocity alone. Save the new bounce beside `cue/cue.wav`
and keep `score.json` and `performance.json` unchanged.
