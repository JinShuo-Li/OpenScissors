---
name: lecture
kind: workflow
title: Bilingual lecture workflow
summary: Present a speaker and slides clearly with bilingual captions, terminology handling, chapter structure, clean voice and readable inset layouts.
tags: [lecture, bilingual, captions, slides, terminology, education]
---
# Bilingual lecture workflow

Goal: a clear instructional cut that keeps the speaker audible and visible,
preserves slide/screen content, presents two languages legibly and structures
chapters with consistent branding.

## 1. Layout and sources

- Keep slides or screen content on the primary video track and the presenter
  on a dedicated overlay track. Choose `multiview.presenter_inset` for a
  corner presenter, `multiview.side_by_side` when slide and speaker are both
  primary, or `multiview.detail_magnifier` to enlarge a diagram region.
- Leave caption safe space free of the presenter box and lower-thirds. Read
  the selected brand pack's `safe.caption` and `safe.vertical` values; for
  portrait delivery use `captions.vertical_safe` to raise or compact cues.
- If the presenter is framed against a bright window or screen, correct with
  `color.backlit_face` and match any secondary camera with `color.match`.

## 2. Captions and language

1. Import transcript words or run requested local analysis:
   `openscissors observe import words.json --asset mic --kind word`.
2. Apply `captions.bilingual` to create primary and secondary cues with
   independent styles and source-word links. Review line wrapping, reading
   speed, name/number protection and missing translation fallbacks.
3. Use `captions.terminology` for names, symbols, units and technical terms
   that must stay consistent between languages. Use `captions.word_emphasis`
   for definitions or key contrasts without over-highlighting.
4. Use `captions.speaker_labels` when multiple speakers or student questions
   appear. Keep labels out of the primary caption block.
5. Check glyph coverage for both languages and any project fonts. The builder
   selects installed fallbacks or reports missing characters; never render
   tofu boxes silently.

## 3. Structure and branding

- Add `graphics.chapter_card` at section boundaries, `graphics.opening_title`
  for the lecture title and `graphics.lower_third` for the lecturer's name and
  department. Use `graphics.data_counter` only for sequential slide/example
  numbering.
- Keep `STUDIO.md` or `brand.pack` configured before text components so colors,
  fonts, layouts and outlines resolve consistently across chapters.
- Mark chapter starts and examples as project markers so later edits can bind
  to them.

## 4. Audio and pacing

- Level quiet and loud speakers with `audio.leveling`, clean background hum
  with `audio.cleanup` and tame harsh sibilance with `audio.deess`. Protect
  intentional pauses after questions.
- Use `dialogue.pause_compress` for long dead air between sections and
  `dialogue.tighten` cautiously—lecture pauses aid comprehension.
- If a question-and-answer exchange repeats or drags, use
  `dialogue.alternate_take` or split the range explicitly; preserve the
  speaker's original timing where it carries meaning.
- Background music, if any, stays very low with `audio.duck` and the fallback
  chain documented.

## 5. Verify and export

- Inspect frames at chapter cards, bilingual captions and inset edges.
- Export captions as VTT/SRT (`openscissors captions export lecture.vtt`) when
  a sidecar is requested; remember SRT/VTT are plain text and ASS retains
  supported styles.
- Render a preview of a representative section before the full export.

## Typical component order

1. `multiview.presenter_inset` / `side_by_side` / `detail_magnifier`
2. `color.match` / `color.backlit_face`
3. `audio.cleanup` → `audio.deess` → `audio.leveling`
4. `dialogue.pause_compress` → optional `captions.vertical_safe`
5. `captions.bilingual` → `terminology` / `word_emphasis` / `speaker_labels`
6. `graphics.opening_title` / `chapter_card` / `lower_third`

## Fallbacks and repair

- Missing translations produce primary-only cues and a fallback hint; supply
  translations rather than machine-translating silently unless the caller asks.
- Missing glyphs select an installed fallback face or report characters; add a
  project `font_file` and confirm face weight/language support.
- Long cues overflow or exceed reading speed: shorten text or split cues, not
  shrink below brand minimums.
- Inset covers slide content: adjust placement/safe area or use side-by-side.
- Cleanup that dulls speech should be reduced; leveling pumping calls for
  slower attack/release or manual gain keys.

## Review focus

Bilingual line balance, terminology consistency, glyph coverage, caption
collisions with insets and lower thirds, voice leveling across speakers,
intelligibility of quiet questions and chapter pacing.
