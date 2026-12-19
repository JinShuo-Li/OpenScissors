---
name: music
kind: workflow
title: Music editing workflow
summary: Shape rhythm, beats, speed ramps, lyrics and performance-driven edits while keeping observed beats separate from authored musical time.
tags: [music, beats, ramp, lyrics, shortening, mastering]
---
# Music editing workflow

Goal: edit picture to music—or music to picture—while keeping beat sources,
tempo structure, audio continuity and the final musical phrase clear.

## Determine the clock

- An observed beat in a recording is not the same as an authored beat in a
  score. Keep imported beat observations separate from project markers and
  from any score tempo map.
- Store picture events in the frame timeline and musical positions in rational
  quarter notes when a score/arrangement is driving the edit. Convert to frames
  and samples only at output boundaries.
- Constant tempo sections are supported first; tempo ramps have a declared
  domain. When a candidate edit changes bar length, compare a tempo change
  with rewriting the pickup or trimming a phrase rather than silently warping
  everything.

## Build the musical edit

1. Analyze or import beats, onsets and speech regions:
   `openscissors analyze music --kind beats|onsets` and
   `openscissors observe import ...`. Keep source ranges and confidence.
2. For a picture edit driven by music, use `rhythm.beat_montage` to place
   shots on beat intervals and `rhythm.action_match` to align action peaks.
   `rhythm.still_push_pull` and `multiview.detail_magnifier` provide slower
   visual motion on sustained phrases.
3. For music driven by picture, mark picture cuts, lyric phrases or dialogue
   boundaries, then use `audio.shortening` for phrase-aware music editing.
   Preview each cut point; preserve a clean continuous master path.
4. Speed changes use `motion.ramp` with beat knots; declare whether source
   extent or output length is preserved. Split at direction changes. Audio
   uses the existing pitch-preserving tempo path.
5. Add lyrics with `captions.lyrics`: keep source word links, split long lines,
   and use `captions.word_emphasis` sparingly for hooks. For bilingual songs,
   combine with `captions.bilingual` and verify safe placement.

## Sound and performance

- Use `audio.duck` for voice-over or spoken sections; keep music keys editable
  and place sidechain only when a live reactive bed is wanted.
- Apply `audio.leveling` to spoken voice, `audio.deess` to sibilant vocals and
  `audio.mastering` to the final master chain. Use `inspect listen --solo` and
  `inspect measure` to check loudness and true peak.
- For instrument performance edits, keep score, performance and render-plan
  representations separate; stable IDs allow regenerating only selected bars
  and voices. Preserve manual timing/vibrato overrides as performance values.
- Preserve protected musical keys, dialogue and ending frames when moving a
  cut. Show conflicting anchors before applying a reflow; leaving a conflict
  unresolved is valid.

## Visual treatment

- Use `transitions.whip_pan` or `transitions.directional_wipe` on strong
  phrases, `transitions.luma_reveal` on build-ups and `color.halation` /
  `color.soft_diffusion` for bloom around highlights. Match the brand palette.
- Title cards (`graphics.chapter_card`, `graphics.opening_title`) should land
  on phrase starts and fully clear before the next lyric line.

## Typical component order

1. `rhythm.beat_montage` → `rhythm.action_match` → `motion.ramp`
2. `audio.shortening` / `audio.duck` / `audio.leveling` → `audio.mastering`
3. `captions.lyrics` (+ `captions.bilingual` when needed) and
   `captions.word_emphasis`
4. `transitions.whip_pan` / `directional_wipe` / `luma_reveal`
5. `color.halation` / `color.soft_diffusion` and `graphics.chapter_card` /
   `graphics.opening_title`

## Repair and limits

- Missing beat data falls back to evenly spaced knots; inspect or import
  beats.
- Short source music cannot be lengthened beyond available media; shorten the
  phrase or select another source and report the fit hint.
- A phrase-aware cut may land off the exact grid when lyrics or sustained
  notes cross the boundary; inspect the crossfade/fade and adjust the phrase
  boundary explicitly.
- Keep nondeterministic or plugin-generated stems labeled and retain a frozen
  stem for exact reproduction.

## Review focus

Listen for phrase truncation, tempo ramps that drift from accents, lyric line
overflow or overlap, ducking pumping, clipping true peaks, and abrupt visual
motion on sustained notes.
