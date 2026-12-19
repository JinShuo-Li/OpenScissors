---
name: promo
kind: workflow
title: Music-led promo workflow
summary: Cut a high-energy promo to a beat grid with montage timing, speed ramps, motivating transitions, punchy titles and mastered music.
tags: [promo, beat, montage, ramp, transitions, titles]
---
# Music-led promo workflow

Goal: a beat-driven promotional cut where picture events land on the music
grid, motion builds energy without hiding key action, typography carries the
brand promise and the soundtrack is clean and consistent.

## 1. Map the music grid

1. Place the music on its own track and analyze or import beats:
   `openscissors analyze music --kind beats` or
   `openscissors observe import beats.json --asset music --kind beat`.
   Record whether beats are observed in the recording or authored; keep the
   distinction when a speed ramp later moves picture against audio.
2. Inspect onsets (`analyze --kind onsets`) for accents between the steady
   grid. Mark structural beats, drops and the ending as markers.
3. Set the project range end to a musically complete phrase; fade music at the
   tail or use `audio.shortening` to edit a phrase-aware cut.

## 2. Assemble shots on the grid

- Use `rhythm.beat_montage` with explicit beat inputs or timeline beat
  observations to place shot clips spanning beat intervals. Supply source
  assets in cycling order and review source cursors so repeated shots show
  new action.
- Match action at cut points with `rhythm.action_match` when source action
  peaks are available; it shifts cuts to nearby peaks within declared limits
  and falls back to the original cut.
- Use `motion.ramp` to fit a piecewise speed curve between beat knots. Decide
  whether source extent or output length is preserved, and inspect the
  integrated source time and audio handling. Avoid direction reversals without
  splitting clips.
- Choose transitions from `dissolve.motion`, `transitions.dip_to_color`,
  `transitions.luma_reveal`, `transitions.directional_wipe`,
  `transitions.whip_pan` and `transitions.foreground_occlusion`. Motivate
  each transition with a beat or gesture; keep hard cuts on impacts.
- Use `multiview.synchronized_four_up` or `multiview.detail_magnifier` only for
  shots that truly need simultaneous views.

## 3. Grade and texture

- Start from `color.match` if shots must match a hero camera; add
  `color.film_contrast` for a bold commercial contrast curve and
  `color.halation` or `color.soft_diffusion` on bright highlights for polish.
- Use `color.grain` lightly on synthetic or clean digital footage to bind
  layers. Keep skin tones protected and verify highlights with `inspect
  scopes`.
- One visual idea per shot: don't stack every texture component.

## 4. Titles and graphics

- Maintain `STUDIO.md` or select a brand pack. Use `graphics.opening_title`
  for the hook, `graphics.chapter_card` for section turns,
  `graphics.data_counter` for numeric proof points, `graphics.lower_third`
  for names/roles and `graphics.rolling_credits` for the end card.
- Key title timing to marker frames or beat timeline frames. Animate scale
  and position with deliberate easing; avoid overshooting the final frame.
- Use `graphics.tracked_label` only when a label must follow a moving subject
  and confirm tracking loss handling.

## 5. Sound finish

- Balance music and any voiceover with `audio.duck` using explicit speech
  regions or live sidechain keys. Run `audio.mastering` last on the master
  bus (or as a documented chain) and check integrated loudness, true peak and
  short-term range with `inspect measure`.
- Shorten a licensed music bed to the edit length with
  `audio.shortening` when phrase boundaries matter; keep fades musical and
  never loop abruptly at a beat.
- Add rhythmic captions or lyrics with `captions.lyrics` when appropriate;
  use `captions.word_emphasis` for punchy spoken phrases.

## Typical component order

1. `rhythm.beat_montage` → `rhythm.action_match` → `motion.ramp`
2. `transitions.*` → optional `multiview.*`
3. `color.match` → `color.film_contrast` → `halation`/`soft_diffusion`/`grain`
4. `audio.shortening` → `audio.duck` → `audio.mastering`
5. `graphics.opening_title` / `chapter_card` / `data_counter` / `lower_third` /
   `rolling_credits`
6. `captions.word_emphasis` or `captions.lyrics`

## Fallbacks and repair

- Missing beats: `beat_montage` and `motion.ramp` fall back to evenly spaced
  knots with beat-grid task hints; inspect or supply explicit beats.
- Too few source frames for a ramp or duration change: the builder scales to
  available source and reports a fit hint; reconsider source extent vs output
  length instead of forcing speed.
- Handle limits shorten or skip transitions with a fallback report; keep the
  strongest cuts hard.
- Loudness swings need gain keys or `audio.leveling` placement, not crushing
  the master limiter. Check stems before and after nonlinear mastering.

## Review focus

Watch beat-to-cut alignment, text readability during fast moves, skin tone
across matched shots, clip repetition, musical fade endings and loudness on
small speakers.
