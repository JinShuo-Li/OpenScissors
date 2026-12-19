# captions.terminology

Use this component to explain domain terms with short glossary callouts. It
matches glossary entries in existing caption cue text or in grouped word/speech
observations, emits top-positioned definition callout cues and optionally adds
inline emphasis ranges for matched terms in existing caption cues. Every
unowned cue and style is preserved.

## Inputs and matching

Supply glossary entries in `params.glossary` (object mapping term to definition)
or `inputs.glossary` (the same object shape, or a list of
`{"term": ..., "definition": ...}` objects). Input entries override matching
parameter entries and are remembered for later reapply/update calls. At least
one non-empty term and definition is required; blank entries and malformed list
entries raise validation errors. `callout_template` supports only `{term}` and
`{definition}` and defaults to `{term}: {definition}`.

`source=auto` prefers existing cues with text (inside the selected range) and
falls back to word observations, then speech observations. Force either path
with `source=cues` or `source=observations`. Observation rows are grouped into
phrases using `max_gap_ms`, `max_duration_ms`, `max_words`,
`split_on_punctuation` and `split_speakers`, preserving speaker attribution.
Matching is case-insensitive by default; `whole_words=true` keeps term edges
made of letters, digits or underscore from touching adjacent word characters.
Longest terms win overlapping matches within a line.

Each distinct term produces at most one callout by default; later occurrences
do not repeat the callout unless `repeat_terms=true`. `max_callouts` caps the
number of generated callout cues (default 3) and records skipped callouts in
metadata and a review hint. With `emphasize=true`, every non-overlapping term
occurrence in an existing cue receives an emphasis range using the separate
emphasis style, leaving pre-existing emphasis ranges intact. Observation
sources produce callouts only because they have no cue text to annotate.

## Styles, ownership and repair

The callout style is named by `style_name` (default `TerminologyCallout`), uses
top-center alignment (`alignment=8`), boxed text and `caption.term_*` tokens;
the inline emphasis style is named by `emphasis_style` (default `TermEmphasis`)
and uses `caption.term_emphasis_*` tokens. Both styles differ and requesting a
name already used by an unowned style raises a collision error. The component
owns every field of generated callout cues and generated styles, plus only the
`emphasis` field path of each existing cue it modifies. Callout cue IDs are
deterministic (`<cue_prefix>-<sanitized term>`, suffixed on collision).

Detach keeps callouts, emphasis ranges and styles. Delete removes unmodified
generated callouts/styles and restores each modified cue's original emphasis
ranges; manual edits on owned fields survive update/reapply and appear as
overrides. Reset a specific field path or the entire instance to regenerate it.
Changing parameters on update rebuilds callouts from preserved unowned cues and
never replicates its own previous callout cues. Renaming a style refuses to
drop an old owned style still referenced by unowned cues.

When no glossary term matches any selected cue or observation, no operations
are proposed (existing owned callouts are restored away), a fallback hint
reports the unmatched terms and, for observation-only sources with no
observations, `word-timestamps` analysis tasks are requested for media audio
assets. Partial matches record `unmatched_terms`, and capped runs record
`skipped_by_limit`, in metadata and review hints.
