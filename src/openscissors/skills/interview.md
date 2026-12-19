---
name: interview
kind: workflow
title: Interview workflow
summary: Build a clean multi-camera interview with synced audio, tight dialogue, B-roll, matched color, branded type and a ducked music bed.
tags: [interview, dialogue, multicam, captions, b-roll, audio]
---
# Interview workflow

Goal: a first cut of a two-camera interview that keeps the continuous master
microphone, tightens only safe dialogue gaps, adds purposeful B-roll and
branded captions, matches camera color and leaves music and loudness under
editorial control.

## 1. Prepare sources and sync

1. Register or ingest each camera, external microphone, B-roll clip and music
   bed (`import`, `ingest`, `relink`, `proxy`). Record a source manifest or
   keep the original project snapshot.
2. Probe assets and synchronize angles:
   `openscissors sync mic cam0 cam1 --by audio`. Use `--by timecode` when
   cameras carry matching timecode. Inspect low correlation scores on noisy or
   repetitive material and fall back to manual offsets.
3. Write or reuse a switch list and build multicam:
   `openscissors multicam switches.json`. A single continuous master stays on
   its own audio track. Keep the master locked or protected while editing
   picture.

## 2. Build the dialogue spine

1. Import an existing transcript or observations:
   `openscissors observe import words.json --asset mic --kind word` or
   `analyze mic --kind speech|beats|words|speakers` when the caller requests
   local analysis. Missing models do not block editing.
2. Tighten inter-sentence gaps conservatively with `dialogue.tighten`
   (`preset=interview`), preserving handles, speaker handoffs, laughter,
   breaths, marked pauses and protected ranges. Use `dialogue.pause_compress`
   when a specific long pause needs shortening rather than global tightening.
3. Choose alternate takes or fix edit points with `dialogue.alternate_take`.
   Use `dialogue.j_cut` and `dialogue.l_cut` around speaker changes to hide
   cuts naturally; emit `dialogue.room_tone_bridge` over abrupt ambience
   changes. Keep a clean continuous master track as the fallback.
4. Protect the marked pause and any manual music keys before ripple edits.

## 3. Shape picture and motion

- Add B-roll on a dedicated video track. For moving-subject reframes use
  `rhythm.subject_follow`; for locked portraits use `rhythm.still_push_pull`
  sparingly. Add `dissolve.motion` or `color.soft_diffusion` only where the
  cut motivates it. Keep action cuts hard.
- Present alternate angles with `multiview.presenter_inset` or
  `multiview.side_by_side` only when both feeds carry information. Avoid
  covering faces with captions or lower thirds.
- Reframe talking heads with `rhythm.stabilize_crop` when sync must stay
  untouched; inspect the tracking keys and tighten bounds before rendering.
- Use `color.match` to align cameras to a chosen reference patch, then correct
  backlight with `color.backlit_face` and finish with a gentle
  `color.film_contrast` or `color.grain` if the brand calls for it. Check
  `inspect scopes` before judging taste.

## 4. Sound and music

- Clean dialogue with `audio.cleanup` at conservative settings; reduce harsh
  sibilance with `audio.deess`; even quiet and loud speakers with
  `audio.leveling` instead of compressing the master into pumping.
- Place the music bed on a music track. Use `audio.duck` with explicit speech
  regions for an editable key envelope (start early, hold through short gaps,
  release smoothly), or keep the live `mix` sidechain when appropriate.
  Preserve any hand-adjusted `gain_keys` as a separate manual layer.
- Set music gain by ear plus `inspect listen --solo music` and `measure`.
  Target the selected brand pack's loudness as a starting point, not an
  automatic win.

## 5. Type and delivery

- Maintain `STUDIO.md` (or select a brand pack with `brand.pack`) before
  applying text components so palette, fonts, safe areas and layouts resolve
  consistently.
- Add `captions.bilingual` when a second language is required; otherwise use
  plain `captions` or `captions.speaker_labels`. Use `captions.word_emphasis`
  for key phrases and `captions.terminology` for names, units or technical
  terms. Never let captions cover the eyes or mouth.
- Add a short `graphics.opening_title` and `graphics.lower_third` identifying
  the speaker; use `graphics.tracked_label` for a moving subject only after
  reviewing tracking loss fallbacks.
- Preview the selection, inspect frames around each fallback, then render.

## Typical component order

1. `dialogue.tighten` / `dialogue.pause_compress`
2. `dialogue.j_cut` / `dialogue.l_cut` / `dialogue.room_tone_bridge`
3. `color.match` → `color.backlit_face` → optional texture
4. `audio.cleanup` → `audio.deess` → `audio.leveling` → `audio.duck`
5. `rhythm.subject_follow` / `still_push_pull` / `dissolve.motion`
6. `captions.bilingual` + emphasis/terminology/speaker labels
7. `graphics.opening_title` / `lower_third` / `tracked_label`

## Fallbacks and repair

- Missing speech observations: components use clip spans with a VAD task hint.
  Import transcript timings before trusting tight gaps.
- Short handles or protected cuts: transitions shorten or skip and report the
  limit; keep the cut hard rather than moving dialogue.
- Missing translation or glyph coverage: the caption builder emits primary-only
  cues and reports missing characters; supply translations or select a font
  that covers the language.
- Tracking loss: `subject_follow`/`tracked_label` fall back to a static or
  last-known position and report `lost_at`; split the range or supply anchors
  with `track-region --resume-at`.
- Manual edits to generated fields survive update; reset explicitly to accept
  new criteria.

## Problematic footage to review

Quiet speech, overlapping speakers, music with vocals, abrupt lighting
changes, mismatched frame rates, short handles and moving subjects crossing
the frame need editorial review beyond synthetic checks.
