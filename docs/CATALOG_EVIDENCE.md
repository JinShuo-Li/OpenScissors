# Catalog evidence for all 48 bundled components

`examples/catalog_evidence.py` generates reproducible evidence for every
bundled component, preset and example. The evidence deliberately separates:

1. **Schema validity** — manifest, params schema, presets, SKILL.md heading,
   examples and example requests validate.
2. **Synthetic-media behavior** — package examples and every bundled preset
   recipe are planned on one shared generated synthetic fixture; examples are
   committed through `Store.commit_component` and reloaded. This is explicitly
   **not real-footage evidence** and says nothing about visual/audio quality.
3. **Real media** — `uncollected`; only generated synthetic media was
   exercised.
4. **Editorial preference** — `uncollected`; no human preference votes or
   ratings were collected. Rankings use deterministic proxies.

```bash
python examples/catalog_evidence.py demo/catalog-evidence --quick  # 3.7 s here
python examples/catalog_evidence.py demo/catalog-evidence          # 6.7 s here
```

The full run writes `catalog_evidence.json` in the chosen output folder. The
targeted test `tests/test_catalog_evidence.py` runs the quick path (skipping
per-recipe store commits while keeping schema, fixture, all 49 example commits
and all 166 recipe plans) and passes in about 3.7 s.

## Shared synthetic fixture

`generate_fixture` writes 12 deterministic files (12.0 s, 64×48, 24 fps, 48 kHz,
FFmpeg `lavfi` + bitexact flags). Generated media is never committed. The full
run records names, sizes and SHA-256 hashes in `fixture.files`:

| File | Bytes | SHA-256 |
| --- | --- | --- |
| `action.mov` | 1160562 | `5facb1c8571c477895c059242c89bb0bec091b16aa6796021a408e01c3ac5104` |
| `cam.mov` | 1160565 | `0f0bf63994274e400072f582cee400c1703c0a5d8fc108b4fa3b40ab2bf6076b` |
| `cama.mov` | 1160563 | `f09b77b516e68837f1f012135be3231c617d77051fa62d16c1a36d5e35b01418` |
| `camb.mov` | 1160565 | `f7367feff75c6b7f1848c751f22a35936d1a62456bf2f94e7c517f95b0bc41e1` |
| `mic.wav` | 1152044 | `900e43fe58de30d584179ae1eae60361ac5f009697e57f7d0f4f7652ef1ce9f5` |
| `mix.wav` | 1152044 | `00c81fe4a36aad71a5772e58ab094e658ae6f3958bc82784c6332fc576b2c369` |
| `music.wav` | 1152044 | `0e9b78733ded7c38a73849537767fc65a50fda8ccd918807d642adb112975696` |
| `score.wav` | 1152044 | `56d1bab97aaaa729a48c3f0f11213a9c556632025b0bd1dd965a75c5f9e712ce` |
| `take2.mov` | 1160565 | `4ba603adee85a2d2e71760ceeeaa2f777c55518e2f29390aab72bd4789eb1cee` |
| `talk.wav` | 1152044 | `0485acc8aa3b75dd356a7c2cefd8047d3173cec5d98b53ce60a582aebccc7786` |
| `tone.wav` | 1152044 | `998630e67a73c3992db3c5a3dcc2fb8a7919ea7522421f5a87afad24a47d0a68` |
| `voice.wav` | 1152044 | `8e5c5c91c0e3323a61039e614c9f722dc9f501aea8df6c829834d190e3a5707d` |

The `.mov` files carry a flat color plus sine audio for the example projects
that reference `cam.mov`, `take2.mov`, `cama.mov`, `camb.mov` and `action.mov`;
the WAV files are distinct sine tones used by audio examples. Solid/card
example assets require no fixture file.

## Measured summary (full run)

| Evidence area | Result |
| --- | --- |
| Components | 48 |
| Presets / recipes | 166 |
| Package examples | 49 |
| Schema | 48/48 valid components, 166/166 presets, 49/49 examples, 0 schema errors |
| Synthetic examples | 49/49 planned, 49/49 store-committed round trip, 49/49 expected metadata matched |
| Component coverage | 48/48 have examples, recovery path notes and editable output |
| Recipe coverage | 166/166 have an example reference, recovery path and editable output record; 165 complete, 1 deterministic failure |
| Direct example coverage | 49 recipes use a direct package example; 117 reuse a component example template with a preset override (reported as a gap) |
| Real-media evidence | uncollected |
| Editorial-preference evidence | uncollected |
| Fallback hint observations | 1 environment-dependent (`captions.bilingual` font fallback) |

Every example and recipe result also records `behavior_not_real_footage: true`
inside synthetic evidence and separate `real_media_evidence` and
`editorial_preference_evidence` statuses on the component.

## Recipe evidence contract

For each of the 166 bundled recipes `(component, preset)` the JSON record stores:

- **Example**: `package_example` name and whether it directly requests this
  preset (`direct: true`) or uses the component's example project with a preset
  override (`template_override: true`). The promotion path from
  `examples/tune_calibration.py` also writes an example
  (`examples/tune-interview.json`), recovery fallback and rollback history for
  the calibrated `audio.duck/interview` preset; see `docs/RUSHES.md`.
- **Recovery path**: headings and notes extracted from the component's
  `SKILL.md` repair/failure/fallback/contraindication/ownership sections. All
  48 components and all 166 recipes have non-empty recovery notes.
- **Editable output**: changed flag, owned field count and sample paths,
  operation kinds, timeline diff (assets/tracks/clips/cues added or changed).
  In the full run every successful recipe also commits through
  `Store.commit_component`; the reloaded document must advance one revision,
  persist the instance and report zero overrides. The quick run marks recipe
  commits `skipped_quick` while examples still perform full commit round trips.

## Failure modes and fallback observations

- **Deterministic recipe failure**:
  `dialogue.alternate_take` preset `earlier-audio` (`offset_ms = -125`) on the
  `single_take` example project fails with
  `ValueError: Alternate take offset moves source_in before zero for clip shot (-1/8s); adjust offset_ms`.
  The example clip begins at source offset zero, so the earlier-audio preset has
  no negative source handle. Its SKILL recovery guidance says offsets that move
  before source zero fail explicitly and to trim the slot or supply a take with
  source handles; `default` and `later-audio` complete on the same fixture. The
  recipe is recorded as failed (`165/166` complete), not hidden.
- **Environment-dependent fallback hint**:
  `captions.bilingual` example `interview` emits a font fallback hint: requested
  caption fonts were missing or lacked required glyphs, so installed fallback
  fonts were selected and recorded for review. This depends on installed system
  fonts; font/glyph fallback recovery guidance is in its SKILL.md.
- No other example plan, schema validation, expected-metadata check or store
  commit failed in the full run.

## Ranking proxies

These are deterministic heuristics, not telemetry or human preference data.
Both scores are recorded for every component, with separate rankings and a
combined priority score.

### Frequency-of-use proxy

`frequency_score = 3*examples + 2*presets + cross_package_mentions + workflow_mentions`

- `examples`: package examples for the component.
- `presets`: bundled preset variants.
- `cross_package_mentions`: occurrences of the component ID in other bundled
  package files (SKILL.md, component.toml, examples JSON/Python; own package
  excluded).
- `workflow_mentions`: occurrences in `docs/WORKFLOWS.md` and
  `examples/deliver_briefs.py`.

Top 10 by frequency:

| Rank | Component | Score | Examples | Presets | Cross-package | Workflow |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `captions.bilingual` | 33 | 1 | 4 | 0 | 22 |
| 2 | `audio.duck` | 20 | 1 | 4 | 0 | 9 |
| 3 | `audio.leveling` | 20 | 1 | 4 | 1 | 8 |
| 4 | `captions.lyrics` | 19 | 1 | 3 | 0 | 10 |
| 5 | `audio.cleanup` | 18 | 1 | 3 | 2 | 7 |
| 6 | `captions.vertical_safe` | 18 | 1 | 3 | 0 | 9 |
| 7 | `color.backlit_face` | 18 | 1 | 5 | 0 | 5 |
| 8 | `dialogue.tighten` | 18 | 1 | 4 | 0 | 7 |
| 9 | `audio.deess` | 17 | 1 | 3 | 1 | 7 |
| 10 | `audio.shortening` | 17 | 1 | 4 | 0 | 6 |

### Correction-cost proxy

`correction_cost_score = params + mean_owned_fields + mean_operations + 2*mean_generated_assets`

- `params`: properties in the component's params schema.
- `mean_owned_fields`, `mean_operations`, `mean_generated_assets`: means over
  the component's successful package examples; generated assets are new assets
  added to the project (for example generated graphics cards).

Top 10 by correction cost:

| Rank | Component | Score | Params | Mean owned fields | Mean operations | Mean generated assets |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `graphics.data_counter` | 138.0 | 11 | 110.0 | 9.0 | 4.0 |
| 2 | `captions.bilingual` | 94.0 | 11 | 82.0 | 1.0 | 0.0 |
| 3 | `multiview.data_overlay` | 85.0 | 18 | 58.0 | 5.0 | 2.0 |
| 4 | `captions.terminology` | 83.0 | 16 | 66.0 | 1.0 | 0.0 |
| 5 | `captions.speaker_labels` | 60.0 | 9 | 50.0 | 1.0 | 0.0 |
| 6 | `multiview.presenter_inset` | 54.0 | 9 | 39.0 | 4.0 | 1.0 |
| 7 | `rhythm.beat_montage` | 53.0 | 4 | 45.0 | 4.0 | 0.0 |
| 8 | `captions.lyrics` | 51.0 | 9 | 41.0 | 1.0 | 0.0 |
| 9 | `graphics.rolling_credits` | 48.0 | 11 | 32.0 | 3.0 | 1.0 |
| 10 | `graphics.chapter_card` | 46.0 | 9 | 32.0 | 3.0 | 1.0 |

### Combined priority

`priority_score = frequency_score * correction_cost_score` (a heuristic for
where catalog evidence and recipe maintenance may matter most).

| Rank | Component | Priority | Frequency | Correction cost |
| --- | --- | --- | --- | --- |
| 1 | `captions.bilingual` | 3102.0 | 33 | 94.0 |
| 2 | `graphics.data_counter` | 1518.0 | 11 | 138.0 |
| 3 | `captions.terminology` | 1245.0 | 15 | 83.0 |
| 4 | `multiview.data_overlay` | 1020.0 | 12 | 85.0 |
| 5 | `captions.lyrics` | 969.0 | 19 | 51.0 |
| 6 | `captions.speaker_labels` | 900.0 | 15 | 60.0 |
| 7 | `graphics.opening_title` | 782.0 | 17 | 46.0 |
| 8 | `multiview.presenter_inset` | 756.0 | 14 | 54.0 |
| 9 | `rhythm.beat_montage` | 689.0 | 13 | 53.0 |
| 10 | `graphics.lower_third` | 660.0 | 15 | 44.0 |

## Per-component evidence index (all 48)

Each row summarizes the machine record. `Schema` is manifest/params/preset/
example validation; `Synthetic fixture` lists committed examples and complete
recipes with the synthetic label; `Recovery path` lists SKILL-derived headings
and note count plus the first guidance excerpt (full notes are stored per
component and per recipe in `catalog_evidence.json`); `Editable output` gives
mean owned fields and operations plus store-commit round trips; ranks are
frequency / correction cost / priority. Real-media and editorial-preference
evidence are `uncollected` for every component.

| Component | Schema | Synthetic fixture | Recovery path | Editable output | Real media | Editorial pref | Ranks F / C / P |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `audio.cleanup` | valid | 1/1 planned/committed; 3/3 recipes | 13 notes — Contraindications and alternatives, Repair and ownership, Useful optional inspections: Strong isolated noise, clicks or reverb require dedicated repair or a better | 3 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 5 / 32 / 28 |
| `audio.deess` | valid | 1/1 planned/committed; 3/3 recipes | 13 notes — Contraindications and alternatives, Repair and ownership, Useful optional inspections: Broad high-frequency harshness or noisy cymbals may be better handled with EQ | 2 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 9 / 48 / 45 |
| `audio.duck` | valid | 1/1 planned/committed; 4/4 recipes | 16 notes — Contraindications and alternatives, Repair, Useful optional inspections: Music is synchronized to picture and must not breathe: skip ducking or lower | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 2 / 35 / 30 |
| `audio.leveling` | valid | 1/1 planned/committed; 4/4 recipes | 8 notes — Repair and ownership, Useful optional inspections: Pumping or noisy gaps: widen `window_ms`/`hop_ms`, lower `max_gain_db`, raise | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 3 / 36 / 31 |
| `audio.mastering` | valid | 1/1 planned/committed; 4/4 recipes | 17 notes — Contraindications and alternatives, Repair and ownership, Useful optional inspections: Per-clip or per-track balance should be fixed with `audio.leveling`, | 5 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 19 / 28 / 25 |
| `audio.shortening` | valid | 1/1 planned/committed; 4/4 recipes | 9 notes — Repair and ownership, Useful optional inspections: Join feels abrupt or clips a consonant/vowel: move the join fade or adjust | 26 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 10 / 14 / 12 |
| `captions.bilingual` | valid | 1/1 planned/committed; 4/4 recipes | 4 notes — Styles, tokens and fallback, Cues, presentation and repair: Built-in manifest tokens provide defaults; presets, `STUDIO.md` and instance `tokens` overri... | 82 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 1 / 2 / 1 |
| `captions.lyrics` | valid | 1/1 planned/committed; 3/3 recipes | 3 notes — Styles, ownership and fallback: The generated style is named by `style_name` (default `Lyrics`), uses bottom-center alignmen... | 41 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 4 / 8 / 5 |
| `captions.speaker_labels` | valid | 1/1 planned/committed; 3/3 recipes | 3 notes — Styles, ownership and repair: The generated style is named by `style_name` (default `SpeakerLabel`), uses top-center align... | 50 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 15 / 5 / 6 |
| `captions.terminology` | valid | 1/1 planned/committed; 3/3 recipes | 3 notes — Styles, ownership and repair: The callout style is named by `style_name` (default `TerminologyCallout`), uses top-center a... | 66 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 16 / 4 / 3 |
| `captions.vertical_safe` | valid | 1/1 planned/committed; 3/3 recipes | 2 notes — Styles, ownership and repair: `style_names` selects specific caption styles; empty updates every style on the sequence. Un... | 3 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 6 / 33 / 29 |
| `captions.word_emphasis` | valid | 1/1 planned/committed; 3/3 recipes | 3 notes — Styles, ownership and repair: The generated style is named by `style_name` (default `WordEmphasis`) and is built from `cap... | 24 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 11 / 16 / 14 |
| `color.backlit_face` | valid | 1/1 planned/committed; 5/5 recipes | 16 notes — Correction, mask policy and fallbacks, Ownership and repair: Total correction stops are `log2(desired / subject) * correction_strength` clamped to `max_e... | 3 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 7 / 29 / 22 |
| `color.film_contrast` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Ownership and repair: Only changed fields are owned: `picture/grade/curve` and, when the multiplier changes satura... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 12 / 43 / 39 |
| `color.grain` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Ownership, conflicts and repair: The builder owns both `picture/grain` and `picture/grain_seed` per target clip. If an unowne... | 4 owned fields, 2 ops avg; 1 commit round trips | uncollected | uncollected | 23 / 37 / 37 |
| `color.halation` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Ownership, conflicts and repair: All three picture fields are owned per target. Because default threshold (`0.75`) and radius... | 3 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 24 / 39 / 40 |
| `color.match` | valid | 1/1 planned/committed; 4/4 recipes | 1 notes — Repair: If a hint reports heavy exclusions or clamping, move the region onto a neutral mid-tone subj... | 3 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 14 / 22 / 20 |
| `color.soft_diffusion` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Ownership, conflicts and repair: Both diffusion fields are owned on each target clip. If an unowned clip already has non-zero... | 2 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 20 / 46 / 44 |
| `dialogue.alternate_take` | valid | 1/1 planned/committed; 2/3 recipes | 2 notes — Failure handling, Ownership and repair: Unknown assets, missing track streams, offsets that move before source zero and takes shorte... | 2 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 39 / 47 / 48 |
| `dialogue.j_cut` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Repair and inspection: Protected ranges overlapping an audio lead are skipped. Listen across each new joint and ins... | 26 owned fields, 2 ops avg; 1 commit round trips | uncollected | uncollected | 38 / 17 / 19 |
| `dialogue.l_cut` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Repair and inspection: Protected ranges overlapping an audio tail are skipped with a hint. Listen across each joint... | 26 owned fields, 2 ops avg; 1 commit round trips | uncollected | uncollected | 40 / 18 / 21 |
| `dialogue.pause_compress` | valid | 1/1 planned/committed; 3/3 recipes | 7 notes — Contraindications and fallback, Output and repair: Do not run across a deliberate comedic beat, a reaction or a live musical | 0 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 41 / 40 / 46 |
| `dialogue.room_tone_bridge` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Inspection and repair: Listen across each filled gap and adjust `level_db`, `fade_frames` or `source_in` directly.... | 13 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 42 / 24 / 32 |
| `dialogue.tighten` | valid | 1/1 planned/committed; 4/4 recipes | 7 notes — Contraindications and fallback, Output and repair: Without speech or word observations the component does not guess; it returns | 0 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 8 / 31 / 27 |
| `dissolve.motion` | valid | 1/1 planned/committed; 4/4 recipes | 12 notes — Contraindications and fallback, Repair: Action cuts that rely on a hard impact may lose timing in the mix; inspect the | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 34 / 41 / 43 |
| `graphics.chapter_card` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Fallback, ownership and repair: All-empty text emits a fallback hint with no timeline operations and `fallback=true`. Apply... | 32 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 25 / 10 / 11 |
| `graphics.data_counter` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: Apply registers all step assets and places all step clips on a newly owned overlay track or... | 110 owned fields, 9 ops avg; 1 commit round trips | uncollected | uncollected | 35 / 1 / 2 |
| `graphics.lower_third` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Fallback, ownership and repair: Empty name and role emit a fallback hint and skip all edits with `fallback=true`. Reapply an... | 32 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 17 / 13 / 10 |
| `graphics.opening_title` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Fallback, ownership and repair: If title, subtitle and kicker are all empty, the build emits a fallback hint, creates no ass... | 32 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 13 / 11 / 7 |
| `graphics.rolling_credits` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Fallback, ownership and repair: Empty or whitespace-only lines emit a fallback hint with no timeline operations and `fallbac... | 32 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 36 / 9 / 13 |
| `graphics.tracked_label` | valid | 1/1 planned/committed; 3/3 recipes | 2 notes — Fallback and loss, Tokens, ownership and repair: If both `label` and `sublabel` are empty, the build emits a fallback hint with no edits. If... | 32 owned fields, 3 ops avg; 1 commit round trips | uncollected | uncollected | 43 / 12 / 16 |
| `motion.ramp` | valid | 1/1 planned/committed; 4/4 recipes | 6 notes — Contraindications and repair: Reverse clips and non-forward source mappings are rejected; make a reversed | 16 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 18 / 20 / 17 |
| `multiview.comparison_wipe` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: The component emits one ordinary `picture` operation and owns the top clip's `picture/mask`... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 44 / 44 / 47 |
| `multiview.data_overlay` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: Generated assets are registered (or updated on reapply), clips are placed on an owned overla... | 58 owned fields, 5 ops avg; 1 commit round trips | uncollected | uncollected | 33 / 3 / 4 |
| `multiview.detail_magnifier` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Aspect validation and failures, Ownership and repair: Both `region` and `box` must be normalized inside the frame with positive width and height.... | 19 owned fields, 2 ops avg; 1 commit round trips | uncollected | uncollected | 26 / 19 / 18 |
| `multiview.four_up` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: The component emits four ordinary `picture` operations and owns only the changed `crop`, `co... | 12 owned fields, 4 ops avg; 1 commit round trips | uncollected | uncollected | 45 / 21 / 23 |
| `multiview.presenter_inset` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Validation and fallbacks, Ownership and repair: `box` must lie inside normalized bounds with positive width and height, `focus` inside `[0,... | 39 owned fields, 4 ops avg; 1 commit round trips | uncollected | uncollected | 21 / 6 / 8 |
| `multiview.side_by_side` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: The component emits an ordinary `picture` operation per clip and owns only the changed `crop... | 6 owned fields, 2 ops avg; 1 commit round trips | uncollected | uncollected | 37 / 23 / 24 |
| `rhythm.action_match` | valid | 1/1 planned/committed; 3/3 recipes | 2 notes — Inputs and fallbacks, Repair and ownership: Select a video track, specific clips or a range. The search is clamped to actual source hand... | 14 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 46 / 25 / 33 |
| `rhythm.beat_montage` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Ownership and repair: The component owns the overlay track only when it creates it and owns every field of its gen... | 45 owned fields, 4 ops avg; 1 commit round trips | uncollected | uncollected | 27 / 7 / 9 |
| `rhythm.stabilize_crop` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Fallbacks and repair: Lost tracking emits partial keys with a fallback hint and `lost_at` metadata. Trajectories t... | 5 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 47 / 30 / 36 |
| `rhythm.still_push_pull` | valid | 1/1 planned/committed; 4/4 recipes | 1 notes — Ownership and repair: The component owns `fit`, `scale`, `x`, `y` and `keys` on the selected clip's picture; other... | 5 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 28 / 26 / 26 |
| `rhythm.subject_follow` | valid | 1/1 planned/committed; 3/3 recipes | 1 notes — Framing, fallback and repair: The emitted picture uses `fit="cover"`, a constant minimum scale and linear x/y keys placing... | 5 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 48 / 27 / 34 |
| `transitions.dip_to_color` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Parameters and fallbacks, Ownership and inspection: `frames` is the requested total transition length, `color` an opaque CSS/hex color, `ease` o... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 29 / 42 / 41 |
| `transitions.directional_wipe` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Parameters and fallbacks, Ownership and inspection: Set `frames`, `direction`, `feather` (0 to 0.5), `ease` (`linear`, `smooth`, `in`, `out`, `i... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 30 / 38 / 38 |
| `transitions.foreground_occlusion` | valid | 2/2 planned/committed; 3/3 recipes | 2 notes — Sweep timing, fallbacks and geometry, Ownership and repair: `lead_frames` takes the foreground from offscreen to the centered covering position, `hold_f... | 25.5 owned fields, 2.5 ops avg; 2 commit round trips | uncollected | uncollected | 22 / 15 / 15 |
| `transitions.luma_reveal` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Parameters and fallbacks, Ownership and repair: Choose `frames`, an easing curve (`linear`, `smooth`, `in`, `out`, `in-out`) and `blend` (`d... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 31 / 45 / 42 |
| `transitions.whip_pan` | valid | 1/1 planned/committed; 4/4 recipes | 2 notes — Parameters and fallbacks, Ownership and inspection: `frames` controls transition length; `direction` accepts `left-to-right`, `right-to-left`, `... | 1 owned fields, 1 ops avg; 1 commit round trips | uncollected | uncollected | 32 / 34 / 35 |

## Limitations

- Synthetic fixture media cannot establish real-footage behavior or
  visual/audio quality; real-media evidence is uncollected.
- Editorial preference is uncollected; no human votes or ratings were held.
- Frequency and correction-cost values are deterministic proxies from bundled
  examples, presets, cross-package/workflow mentions and editable-surface
  counts, not telemetry.
- 117 preset recipes reuse a component example template with a preset override
  because they have no dedicated package example; direct example coverage is
  reported separately (49/166).
- Font fallback hints depend on installed system fonts.
- One preset recipe (`dialogue.alternate_take/earlier-audio`) fails
  deterministically on the shared example project; see failure modes above.
