# Catalog evidence and known failure modes

This index covers all 48 bundled components from [M4.md](M4.md). Each component ships a `component.toml` manifest, strict `params.py`, `build.py` where needed, versioned presets, a synthetic example with expected metadata, and a `SKILL.md` explaining use cases, contraindications, fallbacks, repair and optional inspection. Package Skill text is loaded with `openscissors components skill ID` or MCP `discover(component=ID, include=["skill"])`.

The evidence linked below uses deterministic synthetic fixtures and ownership/fallback assertions. It establishes mechanics, ownership, validation and failure behavior; it does not claim aesthetic quality on real footage. Any real-media evaluation must be recorded separately.

## Audio family

Audio cleanup, ducking, leveling, phrase shortening, de-essing and mastering.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `audio.cleanup` | Apply high-pass rumble filtering, spectral denoise and gentle tonal EQ while preserving the rest of each track mix. | `default`, `broadcast`, `gentle` | Strong isolated noise, clicks or reverb need repair or a better take; denoise alone cannot rescue unusable audio. | `src/openscissors/packages/audio/cleanup/SKILL.md`; examples: `dialogue` |
| `audio.deess` | Enable the de-esser and attenuate the high shelf while preserving low and mid EQ and all other mix fields. | `default`, `gentle`, `strong` | Broad high-frequency harshness or noisy cymbals belong in `audio.cleanup` EQ/source repair; de-essing targets sibilance. | `src/openscissors/packages/audio/deess/SKILL.md`; examples: `sibilant` |
| `audio.duck` | Lower a music bed around speech with editable gain keys, lead-in, hold and release. | `default`, `interview`, `gentle`, `strong` | Skip ducking or lower reduction when music is synchronized to picture; live sidechain remains available via `duck_by`. | `src/openscissors/packages/audio/duck/SKILL.md`; examples: `interview` |
| `audio.leveling` | Measure windowed RMS levels on dialogue clips and write clamped sample-timed gain keys merged with manual automation. | `default`, `gentle`, `podcast`, `strong` | Undecodable media skips that clip with a fallback hint and task; precomputed `inputs.levels` avoids re-decoding and pumping in gaps. | `src/openscissors/packages/audio/leveling/SKILL.md`; examples: `precomputed` |
| `audio.mastering` | Set a validated loudness target and master bus gain, compressor, limiter and EQ while preserving untouched master settings. | `default`, `streaming`, `broadcast`, `gentle` | Fix per-track balance with leveling/cleanup/faders before mastering; heavy master limiting cannot repair a bad mix. | `src/openscissors/packages/audio/mastering/SKILL.md`; examples: `finish` |
| `audio.shortening` | Shorten a music clip to a target end by dropping whole beat-derived phrases, trimming the residual tail and adding editable join fades. | `default`, `phrase-pairs`, `grid-fallback`, `ripple` | Missing beats falls back to a spaced grid when enabled, otherwise emits tasks/fallback hints; constant forward clips only. | `src/openscissors/packages/audio/shortening/SKILL.md`; examples: `music_bed` |

Family evidence: tests/test_catalog_audio.py + tests/test_component_packages.py.

## Captions family

Bilingual caption layout, inline emphasis, speaker labels, terminology, safe placement and lyrics.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `captions.bilingual` | Group word observations into phrase cues, protect names, numbers and units, break lines from measured glyph widths and emit two independently styled language cues with source-word links. | `default`, `compact`, `lecture`, `punchy` | Missing translations yield primary-only cues; missing word data falls back to speech/cue phrases; missing fonts/glyphs select installed fallback or report characters. | `src/openscissors/packages/captions/bilingual/SKILL.md`; examples: `interview` |
| `captions.lyrics` | Turn explicit lyric lines or existing caption/observation text into beat-aligned lyric caption cues using beat observations or explicit beats/spans, managing a generated Lyrics style and preserving unowned cues and styles. | `default`, `hook`, `ballad` | Without explicit lines, auto derives cue text with metadata for reapply; partial beat grids use the fitting prefix with insufficient-beats fallback. | `src/openscissors/packages/captions/lyrics/SKILL.md`; examples: `beat_lines` |
| `captions.speaker_labels` | Group speaker turns from existing cue speakers or word/speech observations using a maximum turn gap and emit deterministic top-positioned speaker label cues with an editable style. | `default`, `lead`, `compact` | Auto source prefers speaker cues then words then speech observations; missing speaker data returns a fallback/task rather than inventing labels. | `src/openscissors/packages/captions/speaker_labels/SKILL.md`; examples: `interview` |
| `captions.terminology` | Match glossary terms in existing caption cues or word/speech observations, emit optional top-positioned definition callouts and optional inline term emphasis while preserving unowned cues and styles. | `default`, `single`, `unlimited` | Unmatched glossary terms stay editable and reported; missing glossary/inputs yields fallback; callouts are capped without deleting source cues. | `src/openscissors/packages/captions/terminology/SKILL.md`; examples: `glossary` |
| `captions.vertical_safe` | Compute side and vertical safe margins from sequence dimensions and orientation, then apply margin, margin_x and optional size scaling to selected caption styles while preserving cues and unowned style fields. | `default`, `portrait`, `compact` | Updates styles only; invalid orientation/margins are rejected and compact portrait sizing scales once without repeatedly shrinking. | `src/openscissors/packages/captions/vertical_safe/SKILL.md`; examples: `portrait` |
| `captions.word_emphasis` | Highlight matching keywords inside existing caption cues with a generated, editable emphasis style while preserving cue text and all unowned styles and cues. | `default`, `high-contrast`, `subtle` | Unmatched keywords are reported; overlap is resolved without duplicate emphasis; existing source cues keep timing and wording. | `src/openscissors/packages/captions/word_emphasis/SKILL.md`; examples: `keywords` |

Family evidence: tests/test_catalog_captions.py + tests/test_component_packages.py.

## Color family

Camera matching, backlit face correction, film contrast, grain, halation and soft diffusion.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `color.backlit_face` | Measure subject and background luma on a clip and lift a dark face with a local grade mask, exposure and gamma correction while preserving existing mask rules. | `default`, `gentle`, `strong`, `gamma-only`, `exposure-only` | Existing masks/crops force a global fallback with hints; missing media yields tasks; no backlight or clips skip with analysis/fallback metadata. | `src/openscissors/packages/color/backlit_face/SKILL.md`; examples: `solids` |
| `color.film_contrast` | Compose a filmic S-curve with toe lift and highlight shoulder rolloff onto any existing grade curve, plus optional saturation scaling. | `default`, `strong`, `matte`, `rich` | Existing non-monotonic curves are preserved with a review hint; only changed curve/saturation fields are owned. | `src/openscissors/packages/color/film_contrast/SKILL.md`; examples: `solids` |
| `color.grain` | Add reproducible monochrome film grain to selected video clips using deterministic per-clip seeds and owned picture fields. | `default`, `fine`, `coarse`, `heavier` | Existing non-zero grain or seed on an unowned clip conflicts and skips/changes safely with a hint; grain is deterministic per clip/seed. | `src/openscissors/packages/color/grain/SKILL.md`; examples: `solids` |
| `color.halation` | Add red-orange highlight bloom to selected video clips with explicit amount, luma threshold and blur radius picture fields. | `default`, `subtle`, `strong`, `broad` | Conflicting unowned halation fields are reported; threshold/radius defaults preserve existing values unless owned. | `src/openscissors/packages/color/halation/SKILL.md`; examples: `solids` |
| `color.match` | Measure a selected reference and target region, then emit independent exposure, neutral-balance and saturation corrections on each target clip. | `default`, `exposure-only`, `balance-only`, `gentle` | All-excluded crops fail clearly; clamps and heavy exclusions are reported in hints; supports explicit reference/target roles or inputs. | `src/openscissors/packages/color/match/SKILL.md`; examples: `solids` |
| `color.soft_diffusion` | Blend selected video clips toward a blurred copy with independent diffusion amount and radius picture fields for a soft glowing look. | `default`, `gentle`, `dream`, `haze` | Existing unowned non-default diffusion fields are preserved/reported; radius/amount validation rejects invalid states. | `src/openscissors/packages/color/soft_diffusion/SKILL.md`; examples: `solids` |

Family evidence: tests/test_catalog_color.py + tests/test_component_packages.py.

## Dialogue family

Breath-safe tightening, pause compression, alternate takes, J/L cuts and room-tone bridges.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `dialogue.alternate_take` | Replace selected clips with alternate takes while preserving timeline slots, grades and sync offsets. | `default`, `later-audio`, `earlier-audio` | Unknown assets, missing streams, offsets before source zero or short takes fail explicitly; no silent partial replacement. | `src/openscissors/packages/dialogue/alternate_take/SKILL.md`; examples: `single_take` |
| `dialogue.j_cut` | Start incoming audio before its picture cut using source handles while keeping timeline sync. | `default`, `short-lead`, `long-lead` | Protected ranges overlapping an audio lead are skipped; short handles either shorten with hint or skip when `allow_shorter=false`. | `src/openscissors/packages/dialogue/j_cut/SKILL.md`; examples: `interview` |
| `dialogue.l_cut` | Carry outgoing audio past its picture cut using source handles while keeping timeline sync. | `default`, `short-tail`, `long-tail` | Protected ranges/short handles skip or shorten with exact suggestions; outgoing audio needs matching source tail handles. | `src/openscissors/packages/dialogue/l_cut/SKILL.md`; examples: `interview` |
| `dialogue.pause_compress` | Shorten eligible silences with linked range extraction while keeping protected pauses. | `default`, `tight`, `gentle` | Intentional pauses, reactions, comedic beats, marked/protected pauses and musical phrases are preserved; missing observations return tasks. | `src/openscissors/packages/dialogue/pause_compress/SKILL.md`; examples: `interview` |
| `dialogue.room_tone_bridge` | Fill gaps between dialogue clips with editable room-tone clips from a supplied recording or quiet source window. | `default`, `quiet`, `provided-tone` | Quietest source windows are decoded or supplied tone is used; missing/undecodable material yields fallback/tasks while edits remain editable. | `src/openscissors/packages/dialogue/room_tone_bridge/SKILL.md`; examples: `gap` |
| `dialogue.tighten` | Compress long inter-sentence gaps toward a target while keeping pauses, handoffs, laughter, breaths and protected media. | `default`, `interview`, `tight`, `gentle` | Without speech/word observations it does not guess: emits VAD task/fallback; speaker handoffs, laughter, breaths, marked/protected pauses stay. | `src/openscissors/packages/dialogue/tighten/SKILL.md`; examples: `interview` |

Family evidence: tests/test_catalog_dialogue.py + tests/test_catalog_core.py.

## Dissolve family

Reference linear-light motion dissolve for cuts.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `dissolve.motion` | Place an eased dissolve across a cut while preserving cut timing, duration, audio continuity and source-handle limits. | `default`, `six-frame`, `soft`, `quick` | Handle shortfalls shorten to the longest feasible window or skip per `allow_shorter`; action cuts/protected ranges are reported/skipped. | `src/openscissors/packages/dissolve/motion/SKILL.md`; examples: `interview` |

Family evidence: tests/test_component_packages.py + tests/test_component_core_edits.py.

## Graphics family

Opening titles, lower thirds, chapter cards, tracked labels, data counters and rolling credits.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `graphics.chapter_card` | Create a centered full-frame chapter card with number, title, subtitle, fade keys and a subtle scale move. | `default`, `documentary`, `snappy` | All-empty text emits fallback with no operations; missing/escaping font paths fail; omitted fonts use installed fallback and text wraps/shrinks. | `src/openscissors/packages/graphics/chapter_card/SKILL.md`; examples: `chapter` |
| `graphics.data_counter` | Build sequential step cards interpolating a numeric range with prefix, suffix, label, decimals, grouping, steps and easing. | `default`, `currency`, `percent` | Span must have at least two frames and valid steps; missing/invalid values or templates fail clearly; registered step assets clean up on delete. | `src/openscissors/packages/graphics/data_counter/SKILL.md`; examples: `metric` |
| `graphics.lower_third` | Build a lower-left name and role panel with slide-in and fade keys on an owned graphics track. | `default`, `interview`, `minimal` | Empty name/role emits fallback without edits; missing clip/range anchoring clamps duration; font path escapes fail and missing fonts use fallback. | `src/openscissors/packages/graphics/lower_third/SKILL.md`; examples: `name` |
| `graphics.opening_title` | Create a centered full-frame opening title card with kicker, title and subtitle lines, fade keys and a subtle scale move on an owned graphics track. | `default`, `cinematic`, `quick` | All empty text emits fallback, creates no assets/clips; missing font paths fail; duration range validation rejects invalid timing. | `src/openscissors/packages/graphics/opening_title/SKILL.md`; examples: `title` |
| `graphics.rolling_credits` | Create transparent multi-line end credits on a card that rolls vertically from below the frame to above it. | `default`, `slow`, `cast` | Empty/whitespace lines emit fallback; over 200 lines or >500-char lines fail; font fallback applies when no project font is provided. | `src/openscissors/packages/graphics/rolling_credits/SKILL.md`; examples: `credits` |
| `graphics.tracked_label` | Follow a subject clip with an animated label card using supplied track points or local optical-flow tracking, with offsets and loss fallback. | `default`, `above`, `smoothed` | Empty label/sublabel or no tracking points emit fallback without edits; loss records `lost_at` and static/last-known positioning. | `src/openscissors/packages/graphics/tracked_label/SKILL.md`; examples: `manual` |

Family evidence: tests/test_catalog_graphics.py.

## Motion family

Reference beat-aligned motion speed ramp.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `motion.ramp` | Fit a piecewise-linear speed curve on beat knots, integrate the source mapping and emit editable retime segments. | `default`, `source-extent`, `output-length`, `dramatic` | Missing beats use spaced fallback knots with beat-analysis hint; reverse mappings rejected; output-length fit scaled to source with hint. | `src/openscissors/packages/motion/ramp/SKILL.md`; examples: `promo` |

Family evidence: tests/test_component_packages.py + tests/test_component_core_edits.py.

## Multiview family

Presenter inset, side-by-side, four-up, detail magnifier, comparison wipe and data-to-frame overlay.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `multiview.comparison_wipe` | Compare two clips on different tracks with a rectangular clip mask on the top clip and a controllable or animated split position that reveals A on the left and B on the right. | `default`, `soft`, `sweep` | Requires two distinct clips/tracks with overlapping spans/top-track arrangement; missing slots/same-track/non-overlap fail explicitly. | `src/openscissors/packages/multiview/comparison_wipe/SKILL.md`; examples: `slider` |
| `multiview.data_overlay` | Render a timed series of data readout cards from explicit frame/value or frame/text entries on an owned overlay track. | `default`, `percent`, `counter` | Empty/missing series returns fallback or explicit failure; unknown template fields or empty rendered strings fail clearly; deduplicated card assets. | `src/openscissors/packages/multiview/data_overlay/SKILL.md`; examples: `score` |
| `multiview.detail_magnifier` | Create a synchronized overlay clip magnifying a normalized source region in a rounded inset box, or reframe an existing detail clip. | `default`, `zoom`, `compact`, `soft` | Requires normalized positive region/box and matching source/canvas aspect; self-overlap/existing-detail conflicts rejected; synchronized mapping preserved. | `src/openscissors/packages/multiview/detail_magnifier/SKILL.md`; examples: `loupe` |
| `multiview.four_up` | Arrange exactly four distinct video clips in a gap-separated 2x2 grid with focus-controlled cover crops and rounded corners. | `default`, `framed`, `dense` | Requires four distinct clips; duplicate, missing or invalid geometry fails instead of reusing one panel. | `src/openscissors/packages/multiview/four_up/SKILL.md`; examples: `grid` |
| `multiview.presenter_inset` | Reframe a presenter clip, or overlay a presenter asset clip, as a rounded bordered inset with an optional canvas-space drop shadow. | `default`, `bottom-left`, `top-right`, `compact` | Invalid box/focus/shadow bounds fail; existing clip mode or input-asset fallback supported; border asset cleaned up when owned. | `src/openscissors/packages/multiview/presenter_inset/SKILL.md`; examples: `corner` |
| `multiview.side_by_side` | Frame two video clips in gap-separated half-canvas panels with focus-controlled cover crops and rounded corners. | `default`, `spaced`, `vertical` | Requires two distinct clips/tracks with positive gap/margin; invalid focus/bounds fail; owns only changed picture fields and optional shadow. | `src/openscissors/packages/multiview/side_by_side/SKILL.md`; examples: `split` |

Family evidence: tests/test_catalog_multiview.py.

## Rhythm family

Action matching, beat montage, subject following, stabilization crop and still push/pull.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `rhythm.action_match` | Roll cuts within real handles so the seam lands on the strongest reachable action peak. | `default`, `tight`, `bold` | Action peaks outside reachable cut plus delta range are ignored; no peak falls back to original cut; protected/neighbor/handle bounds clamp shifts. | `src/openscissors/packages/rhythm/action_match/SKILL.md`; examples: `roll_to_peak` |
| `rhythm.beat_montage` | Assemble editable shots from source assets on a beat grid, cycling sources with exact source cursors. | `default`, `half-bar`, `fast` | Fewer than two beats yields no clips, fallback hint and beat-analysis tasks; short sources fail clearly; source cursors wrap at in-point. | `src/openscissors/packages/rhythm/beat_montage/SKILL.md`; examples: `promo` |
| `rhythm.stabilize_crop` | Smooth a tracked motion trajectory and apply inverse picture keys with enough scale to hide exposed borders. | `default`, `subtle`, `locked-off` | Tracking loss yields partial keys with `lost_at`/fallback; edge-limited stabilization clamps/crops as reported; subtle scale fill math preserved. | `src/openscissors/packages/rhythm/stabilize_crop/SKILL.md`; examples: `trajectory` |
| `rhythm.still_push_pull` | Animate a deliberate zoom and focus drift on a still or video clip with fill-safe picture keys. | `default`, `pull-out`, `pan-across`, `gentle` | Focus points must lie inside frame; `ensure_fill` raises scale to cover canvas; protected/fit validation and manual key overrides preserved. | `src/openscissors/packages/rhythm/still_push_pull/SKILL.md`; examples: `still` |
| `rhythm.subject_follow` | Track a subject and reframe a clip with fill-safe animated picture keys so the subject stays at the chosen anchor. | `default`, `close`, `smoothed` | Tracking loss/absent track yields fallback/static framing with hints; `fit=cover` and minimum scale prevent exposed canvas. | `src/openscissors/packages/rhythm/subject_follow/SKILL.md`; examples: `precomputed` |

Family evidence: tests/test_catalog_rhythm.py + tests/test_catalog_core.py.

## Transitions family

Dip to color, luma reveal, directional wipe, whip pan and foreground occlusion.

| Component | Default behavior | Presets | Known failure modes / fallback | Example and Skill |
| --- | --- | --- | --- | --- |
| `transitions.dip_to_color` | Dip through a chosen opaque color centered on each cut while honoring source handles, protected ranges and edit continuity. | `default`, `dip-to-black`, `dip-to-white`, `quick` | Requires opaque color and valid handles; short handles shorten or skip per `allow_shorter` with requested/suggested frames; protected windows skip. | `src/openscissors/packages/transitions/dip_to_color/SKILL.md`; examples: `interview` |
| `transitions.directional_wipe` | Wipe between selected cuts in one of four directions with feathered edges, easing and linear or display blending. | `default`, `right-to-left`, `top-to-bottom`, `soft-edge` | Rejects invalid direction/feather/ease/blend; handle shortfall shortens/skips with hint; protected transitions stay untouched. | `src/openscissors/packages/transitions/directional_wipe/SKILL.md`; examples: `interview` |
| `transitions.foreground_occlusion` | Hide cuts behind an editable sweeping foreground overlay or generated full-frame panel, with no source-handle requirement on the cut. | `default`, `fast`, `broad` | Requires foreground asset or embedded source and valid geometry/timing; handle limits shorten/skip with hints without baking external files. | `src/openscissors/packages/transitions/foreground_occlusion/SKILL.md`; examples: `hidden_cut`, `provided_asset` |
| `transitions.luma_reveal` | Reveal the incoming shot through a luma-patterned transition that respects source handles and protected ranges. | `default`, `soft`, `linear-light`, `quick` | Short handles shorten to feasible length or skip; invalid easing/blend rejected; protected ranges skipped with report. | `src/openscissors/packages/transitions/luma_reveal/SKILL.md`; examples: `interview` |
| `transitions.whip_pan` | Push cuts through the frame in a chosen direction with motion blur and easing for energetic whip-pan transitions. | `default`, `vertical`, `fast`, `subtle` | Validates direction/motion blur/easing and handles; short handles shorten or skip with exact suggestions; protected ranges skipped. | `src/openscissors/packages/transitions/whip_pan/SKILL.md`; examples: `promo` |

Family evidence: tests/test_catalog_transitions.py.

## Cross-cutting guarantees

- Discovery and package metadata reads are declarative: opening a project or reading manifests never imports builders or executes downloaded code.
- Component actions expand to ordinary project records and commit in one `Store` revision; generated fields are owned, manual edits survive reapply/update, and reset/detach/delete follow the rules in [COMPONENTS.md](COMPONENTS.md).
- Missing observations, handles, fonts, glyphs or media produce explicit hint/task/fallback metadata rather than fabricated results.
- Style tokens resolve built-in defaults, preset, brand pack, explicit `STUDIO.md`, then instance overrides; see [SKILLS.md](SKILLS.md).
- Tests cover examples, preset schemas, ownership flows, validation failures, fallbacks and document-level metadata for every package through the generic component suites and family catalog tests.
