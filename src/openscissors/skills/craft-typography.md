---
name: craft-typography
kind: craft
title: Typography and captions craft
summary: Choose type hierarchy, readable bilingual layouts, safe areas, line breaking and consistent terminology under brand tokens.
tags: [typography, captions, bilingual, safe-area, fonts]
---
# Typography and captions craft

## Hierarchy and brand

Text components resolve tokens from package defaults through preset, selected
brand pack, explicit `STUDIO.md` and instance overrides. Keep palette, font
families, weights, safe areas and title/lower-third layouts in `STUDIO.md` or
a brand pack; adjust instance tokens for one-off needs. Caption color aliases
include `brand.primary` (primary text), `brand.secondary` (secondary language
or accent) and `brand.background` (outline).

Choose one clear hierarchy per layout: title, optional kicker/subtitle, body
caption, speaker label, terminology callout. Avoid mixing more than two weights
in a single caption block. Use size, weight and position before color for
emphasis, and reserve accent color for names, numbers or the active word.

## Captions and bilingual layout

- Keep cues within the safe-area tokens; on portrait or vertical delivery use
  `captions.vertical_safe` rather than shrinking text below readability.
- Split bilingual content at phrase boundaries. Primary and secondary languages
  may share a block only when both remain legible at pacing; otherwise stack
  them with a consistent gap and preserve reading order.
- Protect names, numbers and units from bad breaks with
  `captions.terminology`. Keep terminology consistent across cues and cases.
- `captions.word_emphasis` highlights selected words; don't emphasize entire
  sentences or alternate words distracting from speech.
- `captions.speaker_labels` belongs outside the primary caption block.
- Lyrics (`captions.lyrics`) follow musical phrasing and line breaks, not
  punctuation alone; keep repeat structure readable.
- Exporting SRT/VTT preserves text and timing only; ASS retains supported
  styles. Send fonts separately when licenses permit.

## Fonts and glyphs

- Project font files are declared with `font_file` relative to the project;
  TrueType/OpenType collections accept `font_index`.
- Confirm the requested face, weight and language glyphs exist on the render
  machine. Missing glyphs trigger installed fallback selection or explicit
  missing-character reports—never rely on tofu rendering.
- Rich text supports italic, bold, strikeout, angle, box and scale limits;
  exact weight matching depends on available faces.
- Complex scripts require shaping verification; builders measure per glyph run
  without full complex shaping.

## Layout checks

Inspect representative frames with the longest, shortest and bilingual cues,
plus frames where text overlaps presenter boxes, lower thirds or comparison
wipes. Adjust position and safe areas before reducing font size. Keep title
cards fully readable for their intended beat duration and avoid clipping at
the final frame of animated keys.
