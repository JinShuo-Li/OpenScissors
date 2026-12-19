---
name: research
kind: workflow
title: Research comparison workflow
summary: Present synchronized reference and treatment footage side-by-side with comparison wipes, magnifiers, data overlays, consistent color and precise captions.
tags: [research, comparison, side-by-side, wipe, evidence, captions]
---
# Research comparison workflow

Goal: a trustworthy synchronized comparison of a reference and a treatment
(or two conditions) that makes differences easy to inspect, labels every view
clearly and never misaligns time between the two feeds.

## 1. Synchronize and frame views

- Register both sources and confirm their timing relationship with
  `openscissors sync` or timecode. Keep a continuous master audio path when
  narration or ambient evidence matters.
- Use `multiview.side_by_side` for an always-visible A/B layout,
  `multiview.synchronized_four_up` when two treatments and references must be
  viewed together, `multiview.comparison_wipe` for an interactive split view
  driven by a mask or key and `multiview.detail_magnifier` to inspect a region
  at native resolution.
- Put explicit A/B labels on `graphics.lower_third` or caption cues that do
  not cover the compared region. Mark the comparison midpoint or event frames
  as project markers for later edits.

## 2. Data and proof overlays

- Use `graphics.data_counter` for sequential counters, measurement values or
  example steps. Keep precision, prefix/suffix and grouping clear; don't imply
  statistical significance the data does not show.
- Use `multiview.data_to_frame_overlay` when numeric data should be placed in a
  designated callout area and kept out of the evidence region.
- Use `captions.terminology` for condition names, units and abbreviations so
  labels stay consistent across cues. Use `captions.word_emphasis` to stress
  the exact differing term, not entire sentences.
- Narrated explanations can use `rhythm.still_push_pull` to emphasize a static
  detail, but never animate away from the synchronized comparison timestamps.

## 3. Color and image integrity

- Apply the same grading pipeline and settings to both conditions unless the
  difference in color or texture is the subject of the study. If `color.match`
  is requested, state that it normalizes cameras; if raw comparison is the
  goal, avoid matching away the treatment difference.
- Prefer neutral `color.film_contrast` or none; avoid `color.grain`,
  `color.halation` or `color.soft_diffusion` on evidence unless the study
  explicitly evaluates texture and both conditions receive identical
  treatment.
- Inspect scopes and record any LUT or exposure changes in the project notes.

## 4. Captions and narration

- Apply `captions.bilingual` when the audience needs two languages; keep
  primary and secondary lines outside the comparison content. Use
  `captions.vertical_safe` for portrait/social cutdowns.
- Use `captions.speaker_labels` when a moderator and researcher alternate.
- For spoken narration, level with `audio.leveling`, clean hum with
  `audio.cleanup` and reduce sibilance with `audio.deess`. Avoid music beds
  over evidence audio unless explicitly requested; if needed, duck deeply with
  `audio.duck` and document the level.

## 5. Deliver clearly

- Provide a full-frame preview and, for comparison wipes, inspect both sides
  at the wipe edge to confirm frame alignment.
- Document condition mapping (which clip/track is reference vs treatment),
  source timing offsets, color treatment, any unlabeled uncertainty and known
  limitations in the final response or a project note.

## Typical component order

1. `multiview.side_by_side` / `synchronized_four_up` / `comparison_wipe` /
   `detail_magnifier`
2. Optional `data_to_frame_overlay` or `graphics.data_counter`
3. `color.match` only when normalizing documentation footage is intended
4. `audio.cleanup` → `audio.deess` → `audio.leveling`
5. `captions.bilingual` + `terminology` / `word_emphasis` / `speaker_labels`
6. `graphics.lower_third` / `graphics.opening_title` for condition labels

## Fallbacks and repair

- Misaligned feeds: correct source offsets before building multiview layouts;
  do not animate an offset to hide sync error.
- Wipe edge shows duplicated or skipped frames: check sequence frame rate and
  clip duration mapping, then regenerate at matching source times.
- Counter values missing or malformed: supply explicit values and precision;
  avoid invented data when source values are absent.
- Overlapping labels on small layouts: switch to sequential labels or move the
  caption/label block outside the evidence area.

## Review focus

Temporal alignment across the entire range, label/condition accuracy, data
precision and units, color comparability, caption readability on both sides of
a wipe, and absence of overlays covering the evidence region.
