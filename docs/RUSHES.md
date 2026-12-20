# Rushes fixture, first-cut evaluation and tuning calibration

This document records two reproducible R7 workflows:

1. `examples/rushes.py` + `examples/rushes_cut.py`: a synthetic unsorted shoot,
   logging, selection with explainable exclusions, a component-driven first cut,
   an independently built reference cut, evaluation and scripted revision.
2. `examples/tune_calibration.py`: the tuning workbench applied to synthetic
   interview cases split by shoot, speaker and reviewer policy, with blind
   comparisons, preserved disagreements, a real preset promotion and rollback
   history.

Both scripts write everything into a caller-supplied output folder. No generated
media, project workspaces or local promoted components are committed.

```bash
python examples/rushes.py demo/rushes --seconds 4 --overwrite
python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite

python examples/tune_calibration.py demo/tune-calibration
python examples/tune_calibration.py demo/tune-calibration --quick
python examples/catalog_evidence.py demo/catalog-evidence --quick
```

## 1. Synthetic rushes fixture

`examples/rushes.py` generates 17 deterministic synthetic source files at the
requested duration (`--seconds`, default 4.0) with FFmpeg `lavfi` sources,
`-fflags +bitexact`, `-flags:v +bitexact` and `-map_metadata -1`. Each media
file is fingerprinted with SHA-256 and technically logged in `rushes.json`
next to `rushes.spec.json`. Two separate generations produce identical
fingerprints for all 17 rushes (verified by `tests/test_rushes.py`; 2-second
fixture generation plus logging takes about 2.2 s here).

### Shoot inventory

| Rush ID | Kind | Scene | Speaker | Camera | Take | Declared cue | Synthetic condition |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `harbor_host_a_take1` | take | harbor | host | A | 1 | blue | normal take + magenta burned-in label box |
| `harbor_host_a_take2` | take | harbor | host | A | 2 | blue | clean alternate take |
| `harbor_host_b_take1` | take | harbor | host | B | 1 | blue | clean alternate angle |
| `harbor_host_a_blur` | take | harbor | host | A | 3 | blue | box blur (out of focus) |
| `harbor_host_a_overexposed` | take | harbor | host | A | 4 | blue | +0.6 brightness overexposure |
| `harbor_cue_conflict` | take | harbor | host | C | 1 | blue | red frame (conflicting visual cue) |
| `harbor_broll_pan` | broll | harbor | — | B | 1 | blue | clean B-roll |
| `harbor_room_tone` | room_tone | harbor | — | — | — | — | pink noise bed, seed 7 |
| `studio_guest_a_take1` | take | studio | guest | A | 1 | green | normal take |
| `studio_guest_a_take2` | take | studio | guest | A | 2 | green | clean alternate take |
| `studio_guest_b_take1` | take | studio | guest | B | 1 | green | clean alternate angle |
| `studio_guest_a_silent` | take | studio | guest | A | 3 | green | digital silence |
| `studio_guest_a_clipped` | take | studio | guest | A | 4 | green | sine +20 dB, clipped |
| `studio_cue_conflict` | take | studio | guest | C | 1 | green | red frame (conflicting visual cue) |
| `studio_broll_detail` | broll | studio | — | B | 1 | green | clean detail B-roll |
| `studio_room_tone` | room_tone | studio | — | — | — | — | pink noise bed, seed 11 |
| `music_bed` | music | studio | — | — | — | — | quiet 220 Hz sine bed |

The harbor takes use saturated blue and the studio takes saturated green.
The two unusable cue-conflict files are red while their spec declares the scene
cue. The repair case is a normal take with a magenta rectangle at pixel box
`[10, 8, 44, 14]`, detected from hue/saturation/value pixels and reported as a
`burned_in_label` issue with `severity: "repair"` and that bounding box.

### Technical log metrics and thresholds

Per rush, `log_rushes` records streams and duration from PyAV, video metrics
(sampled every fourth frame: mean luma, OpenCV Laplacian variance sharpness,
mean hue/saturation over saturated pixels, artifact bounding box) and audio
metrics (FFmpeg native-channel `f32le` decode; RMS, peak, fraction of samples
with absolute value at or above `0.999` for clipping).

| Check | Threshold / rule | Issue code | Severity |
| --- | --- | --- | --- |
| Overexposure | mean luma > 0.80 | `overexposed` | reject |
| Focus | Laplacian variance < 20.0 | `out_of_focus` | reject |
| Visual cue | circular hue distance from declared cue hue > 25° | `visual_cue_conflict` | reject |
| Silence | RMS < 0.003 | `silent_audio` | reject |
| Clipping | clipped sample ratio > 0.01 | `clipped_audio` | reject |
| Burned-in label | ≥ 20 magenta artifact pixels in artifact hue band | `burned_in_label` | repair |

Measured fixture summary (2 s and 4 s runs agree):

- total 17, usable 11, unusable 6, needs repair 1;
- by kind: take 12, broll 2, room_tone 2, music 1;
- by scene: harbor 8, studio 9;
- by issue: `burned_in_label` 1, `clipped_audio` 1, `out_of_focus` 1,
  `overexposed` 1, `silent_audio` 1, `visual_cue_conflict` 2;
- measured 2 s examples: normal take luma 0.3822, Laplacian sharpness 294.9,
  hue 109.3° (blue), saturation 0.86, artifact box `[10, 8, 44, 14]`; blur
  sharpness 1.83; overexposed luma 0.946; cue-conflict hue 0.59°; silent RMS 0
  and peak 0; clipped RMS 0.795, peak 1.0, clip ratio 0.42; harbor room tone
  RMS 0.0028; music bed RMS 0.0094.

Each log entry also stores `usable`, `needs_repair`, `quality_score`
(`max(0, 1 - 0.3*rejects - 0.1*repairs)`), declared cue, camera, take, speaker
and scene.

## 2. Selection and explainable exclusions

`rushes_cut.select_rushes` works from the logged records only:

- Unusable rushes are excluded first. Only cue-conflict rejects are classified
  `visual_cue_conflict`; every other reject is `technical`, with issue codes
  and messages in `detail`.
- Usable takes are grouped by `(scene, speaker, camera)`. The lowest take
  number wins; later takes are excluded as `alternate_take` with both quality
  scores in `detail`.
- For each `(scene, speaker)`, camera A wins the single-camera cut. Other
  angles become `alternate_angle` exclusions explaining the camera choice.
- B-roll, both scene room tones and the music bed are carried into selection.
- Selected entries include a source range in frames computed by `plan_geometry`
  (source video/voice windows share the same `source_in` so picture and sync
  audio stay aligned).

Measured selection for the 4 s fixture (`selection.json`):

- total 17, selected 7, excluded 10;
- exclusions by reason: `alternate_angle` 2, `alternate_take` 2, `technical` 4,
  `visual_cue_conflict` 2;
- selected: `harbor_host_a_take1`, `harbor_broll_pan`, `studio_guest_a_take1`,
  `studio_broll_detail`, `harbor_room_tone`, `studio_room_tone`, `music_bed`.

Every exclusion carries an `id`, `reason`, `codes` and human-readable `detail`.
`tests/test_rushes.py` asserts the exact reason for a duplicate take, alternate
angle, technical blur and cue conflict.

## 3. First cut assembled with public APIs

`examples/rushes_cut.py` builds projects through `Store` and
`Store.commit_component(ComponentEdit(...))`, not private helpers. The draft
first cut (`first_cut.osc.json`, 11 revisions) applies:

1. `color.match` on harbor (`match_harbor`: reference `v_harbor_host`, target
   `v_harbor_broll`) and studio (`match_studio`: reference `v_studio_guest`,
   target `v_studio_broll`), with `sample_frames=3` and exposure, balance and
   saturation strengths at `1.0`.
2. `rhythm.action_match` on V1 with action peaks supplied from the synthetic
   action grid (`search_frames=8`, `min_motion=0.002`).
3. `dialogue.pause_compress` on V1 and A1 with word observations derived from
   the deterministic word fractions: `min_pause_ms=250`, `target_pause_ms=150`,
   `handle_ms=50`, `fade_ms=15`, `compress_speaker_handoffs=false`,
   `respect_markers=true`. Disabling handoff compression avoids an unwanted
   extra cut between the host and guest speakers.
4. Music bed placed on A2 for the full timeline duration.
5. `audio.duck` on the voice/music roles using resolved speech observations:
   `lead_ms=100`, `attack_ms=80`, `reduction_db=8.0`, `hold_ms=250`,
   `release_ms=600`.
6. `graphics.opening_title` and `graphics.lower_third` with the brief text,
   derived spans/fades after pause compression and safe fade lengths.
7. A V2 solid-color repair patch asset (`repair_patch_blue`) with an ordinary
   editable `Picture` rectangle mask computed from the logged artifact box plus
   3 px padding, `feather=0.06`, `action="clip"`, `radius=12`.

The reference cut (`reference_cut.osc.json`) is built independently through the
same component path and keeps the same pause and action parameters so the
timeline is identical. It changes only the editorial preferences that the
evaluation compares: duck `reduction_db=11.0`, `hold_ms=300`,
`release_ms=380`; title/lower-third fade, scale/slide distances and slide
frames; `color.match` `saturation_strength=0.75`; repair mask `feather=0.12`.

Measured 4 s component metadata (draft):

- `rhythm.action_match`: 3 cuts, 3 matched, 1 applied (`48 → 52`, delta 4,
  target 52), no fallback.
- `dialogue.pause_compress`: 3 pauses found, 2 compressed, 26 frames removed
  across spans `[19, 32)` and `[67, 80)`, 1 skipped as `speaker_handoff`.
- `audio.duck`: `music_gain_keys=6`, `ducked_gain_db=-8.0`,
  `first_gain_db=0.0`, no fallback.
- Titles: opening span `[0, 19)`, 3 lines, 6 keys, `fade_frames=3`; lower third
  span `[39, 54)`, 2 lines, 6 keys, `fade_frames=3`; no fallback and
  `fade_fits_span=true`.
- Final V1 shots: `[0, 19)` harbor host, `[19, 39)` harbor B-roll,
  `[39, 54)` studio guest, `[54, 70)` studio B-roll (70 frames at 24 fps).

This fixture derives `fade_frames=0` or at least 2. The earlier duplicate
keyframe at `fade_frames=1` was fixed across `graphics.opening_title`,
`graphics.lower_third`, `graphics.chapter_card` and `graphics.rolling_credits`
by `component_support.fade_opacity_keys`, with a regression check in
`tests/test_catalog_graphics.py`.

## 4. Evaluation harness and optional human vote format

`evaluate_cut(project, reference, log, votes=None, rendered=None,
rendered_path=None)` reports deterministic, reference-based metrics and keeps
human preference separate:

- **Manual corrections**: flattens every component instance parameter and the
  repair mask against the reference; each correction records `target`,
  `parameter`, `draft`, `reference` and how to apply it
  (`component_reapply` or `ordinary_picture`).
- **Meaning errors**: compares shot count and assets, speaker coverage per
  shot midpoint, title/lower-third text against brief/reference, repair
  presence and coverage of the first shot span.
- **Audio continuity**: A1 coverage against the V1 duration (gaps/overlaps),
  video/audio sync drift for clip pairs sharing an asset (`max_drift_frames`),
  and optional rendered-audio window analysis (0.1 s windows; silent window
  threshold 0.005 RMS).
- **Title legibility checks**: metadata text, span, fade, key count, line
  count, fallback, font file and whether fade fits span.
- **Render check**: decodes the rendered MP4 and counts magenta artifact pixels
  inside the logged artifact bounding box; `artifact_visible` is true when any
  sampled frame still shows them.
- **Preference**: when no vote file is supplied, `preference.status` is
  `uncollected` and names the expected format. When supplied, the vote counts
  and per-scope counts are embedded.

### Vote file format (`openscissors.rushes_votes/1`)

`votes_template.json` is written on every run. Keep private votes out of Git.

```json
{
  "format": "openscissors.rushes_votes/1",
  "votes": [
    {
      "evaluator": "reviewer-a",
      "timestamp": "2026-12-20T10:00:00Z",
      "scope": "cut",
      "preference": "first_cut",
      "reason": "clear opening"
    }
  ]
}
```

`preference` is one of `first_cut`, `reference`, `tie`, `reject_both`.
`load_votes` validates the format, requires an evaluator on every vote and
returns `status: "collected"`, total counts, per-scope counts and the votes.
`tests/test_rushes.py` exercises all four preferences, per-scope aggregation
and invalid-format/invalid-preference rejection. Human preference votes are
not collected in this repository.

### Scripted revision and measured results

`apply_corrections` copies the first-cut project to `revised.osc.json` and
applies the reference corrections through ordinary public edits (component
`reapply` and `Visual` for the repair mask), timing the wall clock.

Measured 4 s run (`--render`, output folder outside the repository):

| Metric | First cut | Scripted revision |
| --- | --- | --- |
| Acceptable | false | true |
| Meaning errors | 0 | 0 |
| Manual corrections | 11 | 0 |
| Audio coverage / gaps | covered / none | covered / none |
| Max sync drift | 0.0 frames | 0.0 frames |
| Opening title | 3 lines, 6 keys, span `[0,19)`, fade 3 | same timeline |
| Lower third | 2 lines, 6 keys, span `[39,54)`, fade 3 | same timeline |
| Rendered artifact pixels | 0, `artifact_visible=false` | 0, `artifact_visible=false` |
| Rendered audio RMS / min window RMS / silent windows | 0.088446 / 0.087914 / 0 | sampled in evaluation |
| Revision elapsed | — | 0.255724 s |

The 11 first-cut corrections at 4 s are: duck `hold_ms 250→300`,
`reduction_db 8.0→11.0`, `release_ms 600→380`; lower third
`fade_frames 3→2`, `slide_distance 0.18→0.12`, `slide_frames 5→4`; both
`color.match` instances `saturation_strength 1.0→0.75`; opening title
`fade_frames 3→2`, `scale_start 0.94→0.98`; repair mask
`picture/mask/feather 0.06→0.12`. The 2 s run records 9 corrections because
the shorter spans derive different fade/slide values.

Timings from `report.json` (measurement basis `synthetic_scripted_harness`,
machine-specific):

- generate and log rushes: 2.508644 s; selection: 0.000219 s;
- first cut build: 0.516259 s; reference build: 0.490226 s;
- first cut render: 0.363280 s; scripted revision: 0.255724 s;
- time-to-acceptable-revision wall (`generate_and_log_rushes + selection +
  first cut build + scripted revision`): 3.280846 s;
- revised render: 0.169874 s; total CLI wall including the 4 s render:
  4.64 s.

`revised.mp4` and `reference_cut.mp4` are byte-identical in this run (SHA-256
`590cd08f463c8001fab1aa700f50486280b2fe5d7ea45e96468b7ab637c05baf`), showing
that the accepted revision converged to the reference cut. This wall-clock is
the scripted correction mechanism, not a human or unfamiliar-agent editing
time.

## 5. Tuning calibration (`examples/tune_calibration.py`)

The calibration runs the real tuning workbench (`create_case`, `sweep_case`,
`compare_case`, `record_decision`, `report_cases`, `promote_preset`) on four
synthetic interview cases crossing two shoots and two speakers:

- cases: `harbor-host`, `harbor-guest`, `studio-host`, `studio-guest`;
- material `synthetic-interview`, `source_session` = shoot, `speaker` = host or
  guest, audio.duck on voice/music roles;
- 3.0 s synthetic cam/voice/music media per case; two discrete explicit speech
  regions per case separated by about 1 s of music bed;
- baseline default request: `reduction_db=8.0`, `hold_ms=250`,
  `release_ms=600`, `lead_ms=100`, `attack_ms=80`;
- manual reference branch `branch:manual`: a `Mixdown` carrying gain keys from
  `reduction_db=10.5`, `hold_ms=300`, `release_ms=400` (no component instance);
- candidate grid: `hold_ms=[300]`, `reduction_db=[8.0, 10.5, 11.0]`,
  `release_ms=[400]` (three candidates after deduplication).

The workbench `tune.py` optional `speaker` metadata was added for cases,
decisions, reports, grouping and CLI filters (`--speaker`); existing
`tests/test_tune.py` passes. `docs/TUNING.md` should mention this optional
field (integrator documentation wiring).

### Blind comparisons and deterministic reviewer policies

Each case renders three blind comparisons with hidden variant names and
deterministic seeds: `default` vs clarity-best candidate, restraint-best vs
clarity-best, and the candidate matching the manual parameters vs the manual
branch. Two documented deterministic policy proxies record decisions (they are
not human preferences; `correction_seconds` is `None`):

- `creator-clarity`: target depth 11.0 dB, recovery window 800 ms, recovery
  weight 1.0, tie tolerance 0.25, rejects depth < 6 dB or recovery penalty
  > 4 dB.
- `creator-restraint`: target depth 8.0 dB, recovery window 650 ms, recovery
  weight 2.0, same rejection guards and tie tolerance.

Depth is the maximum attenuation at speech points; recovery penalty is the
remaining attenuation `recovery_ms` after each speech region ends. The manual
match candidate (`reduction_db=10.5`, hold 300, release 400) produces the same
gain-key metrics as the manual branch (depth 10.5 dB, recovery penalty 0), so
both policies record a tie rather than inventing a winner.

### Measured calibration results (full four-case run)

- 4 cases, 12 blind comparisons, 24 decisions (`2 policies × 3 comparisons ×
  4 cases`), 8 groups keyed by material × shoot × speaker × editor.
- Choice counts: `a=8`, `b=8`, `tie=8`, `reject_both=0`.
- Discard count/rate: 0 / 0.0 (SE 0.0); tie rate 0.333333.
- Correction samples 0, median correction `null`, upper-tail `null`, bootstrap
  95% CI for median correction `null` (uncollected correction times).
- Preview cost: total 7422.024 ms, median 308.117 ms.
- Splits by shoot (`harbor`, `studio`) and by speaker (`host`, `guest`): each
  12 decisions with `a=4, b=4, tie=4`; by creator: clarity 12 decisions
  `a=0, b=8, tie=4`; restraint 12 decisions `a=8, b=0, tie=4`. Every group has
  3 decisions, 1 tie and 0 discards.
- Case bests: clarity selects `candidate-03` (`reduction_db=11.0`)
  in all cases; restraint selects `candidate-01` (`reduction_db=8.0`) in all
  cases; manual match is `candidate-02` (`10.5`).
- Disagreements preserved: 8 comparison pairs have differing editor choices
  (`default-vs-clarity` and `restraint-vs-clarity` in every case). The
  restraint policy's choice of the old `default` over `candidate-03` is
  recorded by the workbench as 4 regressions (one per case).
- Limitations: synthetic tone media cannot establish aesthetic quality;
  decisions come from deterministic proxy policies, not human votes;
  correction times and human preference are uncollected; the sample is four
  cases.

### Real promotion, failure evidence and rollback

`promote_preset` promoted the clarity-winning candidate as bundled preset
`interview` for `audio.duck` in the calibration workspace:

- manifest version 1.0.0 → 1.0.1; registry source becomes `local`;
- new params: `lead_ms=100`, `attack_ms=80`, `reduction_db=11.0`,
  `hold_ms=300`, `release_ms=400` (lookahead null);
- previous bundled `interview` preset (8 dB, hold 250, release 600) archived to
  `presets/.history/interview-1.0.0.json` with rollback metadata and change
  summary;
- generated example: `examples/tune-interview.json`;
- fallback preset `gentle`, with fallback condition covering speech at timeline
  zero, continuous speech or rhythm-critical music and pointing at the archived
  history file;
- use conditions record discrete speech regions ≥ 0.3 s separated by about 1 s
  of music bed, continuous audible music between phrases, and the synthetic
  two-shoot/two-speaker material class.

Executed failure probe: planning the promoted preset on synthetic continuous
speech from `0` to `3` s reported `ducked_gain_db=-11.0`,
`missing_lead_in=true`, `start_clamped=true`, `end_clamped=true`,
`fallback=false`, `music_gain_keys=2`, and emitted the audio hint "Speech starts
inside the available lead-in window; the envelope was clamped at timeline
zero." Documented failure conditions: continuous narration/zero start; music
synchronized to picture; overlapping speakers/crosstalk; real-footage aesthetic
preference uncollected. The 4 observed regressions above are also stored as
failure examples.
