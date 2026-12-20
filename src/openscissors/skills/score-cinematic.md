---
name: score-cinematic
kind: task
title: Cinematic reveal
summary: Shape one earned reveal with strings, horn, contrabass and drums, preserving space for narration.
tags: [scoring, cinematic, orchestration, reveal, dynamics]
---
# Cinematic reveal

Mark a single hero frame and the last spoken word before it. Give the cue
one peak. Start with the moment the viewer understands the scale of the
scene, even if the wide shot began earlier.

```sh
openscissors scoring style cinematic --bars 8 --out cue
```

At 96 BPM each 4/4 bar lasts 2.5 seconds. To land the final downbeat on the reveal,
start the cue 17.5 seconds earlier. If there is less lead-in, choose an
earlier bar or shorten the buildup. Preserve the picture lock.

In a copy of `cue/cue.mid`, reserve the upper horn register for the reveal.
Thin the opening to contrabass and a single string line. Bring the inner
strings back in contrary motion, then leave an eighth-note gap before the
accent. Compare a single low drum stroke with a version where the location
sound supplies the impact. Remove any doubled hit that flams.

Keep horn attacks clear of the narrator's stressed vowels. Check the bass
and drum together on headphones and the melody on small speakers. If the
result feels oversized, retain the string movement and remove the horn
entrance. Bounce the alternative separately and keep `cue/cue.wav` plus
the original score and performance JSON for recovery.
