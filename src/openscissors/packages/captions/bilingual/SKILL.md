# captions.bilingual

Use this component to turn word-timed observations into phrase cues in two
languages. Each phrase becomes a primary cue and, when a translation is
available, a secondary cue with the same span, speaker and source-word links.
The two languages use independent `Caption` style records so either can be
restyled or edited without disturbing the other.

## Inputs

- Word observations are resolved through the selected tracks, clips and range.
  Without word observations the component falls back to speech observations
  (primary text only) with a hint and a missing-word analysis task; with no
  observations it returns no operation plus an analysis task.
- Supply translations in `inputs.translations` as an ordered list matching the
  generated phrases or as an object keyed by the phrase text, the phrase's
  joined observation IDs or its first observation ID. List/dict names may
  also use `inputs.secondary_texts`. Missing translations omit the secondary
  cue and raise a fallback hint rather than blocking primary captions.
- `inputs.protected_terms`, `inputs.names` and the token
  `caption.protected_terms` add multi-word names or terminology that phrase
  grouping and line wrapping will not split. Built-in heuristics also keep
  honorifics with names, numbers with units and currency with amounts intact.

## Phrase grouping and layout

Words are grouped across pauses up to `max_gap_ms`, sentence punctuation,
speaker turns, `max_words` and `max_duration_ms`, but never through a protected
boundary. Text is measured with real glyph advances from the resolved font;
lines wrap greedily at spaces or CJK character boundaries using
`line_width_fraction` of sequence width while respecting protected terms and
punctuation line-break rules. Long unbreakable tokens are split only when
necessary.

## Styles, tokens and fallback

Built-in manifest tokens provide defaults; presets, `STUDIO.md` and instance
`tokens` override them in that order. Supported tokens include
`caption.primary_font`, `caption.secondary_font`, `caption.primary_color`,
`caption.secondary_color`, `caption.outline_color`, `caption.shadow_color`,
`caption.primary_size`, `caption.secondary_size`, `caption.outline_width`,
`caption.shadow`, `caption.primary_margin`, `caption.secondary_margin`,
`caption.primary_bold`, `caption.secondary_bold` and the optional
`caption.{primary,secondary}_font_file` / `_font_index`. Color and font aliases
(`brand.*`, `color.*`, `type.*`) resolve through the token precedence chain.

Fonts are selected with fontconfig. A comma-separated family list is tried in
order; if none is installed the matched system family is used and recorded as
a fallback. Required characters are checked against the selected font's cmap;
when glyphs are missing, installed fonts covering the text are searched and a
fallback family is selected and recorded. If no installed font covers a
character it is listed in metadata and a review hint, while measurement
continues with a fallback advance. Explicit `font_file` values must stay inside
the project root and are validated with fontTools.

## Cues, presentation and repair

Generated cue IDs are deterministic (`<cue_prefix>-<first observation>.primary`
and `.secondary`, with a suffix on collision). `source_words` links preserve
each word observation's ID, asset and exact source seconds on both language
cues. Primary and secondary blocks are placed with their independent style
sizes and vertical margins; metadata and the inspect hint include glyph line
widths, normalized occupied regions, per-cue reading speed, block overlap
checks and word-link counts.

Read the inspect hint for `line_overflow`, reading-speed warnings or overlaps
and adjust `max_words`, line width, style sizes/margins or tokens. Manually
edited text, span, style, speaker or source links are reported as overrides and
preserved on update/reapply; reset one field path or the instance to regenerate
it. Existing cues and styles not created by the instance are preserved.
Detaching keeps all cues and styles; deleting removes only unmodified owned
cues/styles after checking remaining style references.
