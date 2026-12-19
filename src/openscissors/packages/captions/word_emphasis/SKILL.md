# captions.word_emphasis

Use this component to emphasize literal keywords already present in caption
cues without retiming or rewriting text. It scans existing cues, adds
half-open Unicode code point emphasis ranges for matching keywords and creates
one editable caption style used by those ranges. Cue text, spans, speakers,
source-word links and every unowned cue or style stay untouched.

## Inputs and matching

Supply keywords through `params.keywords`, `inputs.keywords` (a string with
comma/semicolon/newline separators or a list of strings), or both. Input
keywords are combined with parameter keywords, preserving order and dropping
exact duplicates. When an existing instance is reapplied without inputs, its
stored input keywords are reused.

Matching is case-insensitive unless `case_sensitive=true`. With
`whole_words=true`, keyword edges made of letters, digits or underscore must
not touch adjacent word characters; disable it for CJK or partial-word
highlighting. `max_highlights` caps the number of added ranges (zero means no
limit). Only cues overlapping the selection range are scanned. Pre-existing
emphasis ranges are preserved and a keyword match overlapping one is skipped,
so emphasis ranges remain ordered, disjoint and inside cue text.

## Styles, ownership and repair

The generated style is named by `style_name` (default `WordEmphasis`) and is
built from `caption.emphasis_*` tokens plus the shared outline/shadow tokens.
An existing unowned style with the requested name raises a collision error
instead of being overwritten. A matched cue must have an ID because the
component owns each modified cue's `emphasis` field path; the instance also
owns every field of its generated style.

Detach keeps the highlights and style. Delete restores each cue's original
emphasis ranges and removes the unmodified generated style; manual edits to
owned fields are preserved and reported as overrides on update/reapply. Reset
one path (for example `sequences/main/cues/cue-1/emphasis`) or the whole
instance to regenerate owned fields. Renaming `style_name` on update moves
emphasis ranges to the new style and removes the old owned style after
verifying nothing else references it.

When no keyword matches any selected cue, no emphasis is added and a fallback
hint explains the mismatch with the unmatched keyword list. Keywords that did
not match in a partially successful run are reported in metadata and a review
hint. Inspect the resulting cues with `inspect captions --scope bounds` or
`inspect sheet`; restyle highlights by editing the generated style or the
emphasis ranges directly.
