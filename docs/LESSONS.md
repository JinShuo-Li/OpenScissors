# Editing lessons: tutorial evidence and synthetic rebuilds

This file records R7 field lessons for six editing techniques: dialogue
ducking, pause compression, shot matching, action cuts, title legibility and
local repair. Each technique separates what was actually inspected from what
remains inferred, and points to a rebuild on owned synthetic material generated
by `examples/rushes.py` / `examples/rushes_cut.py`.

## Research method and blockers (2026-12-20)

No fabricated tutorial entries appear here. The only external pages inspected
were official Apple Final Cut Pro User Guide pages fetched directly with
WebFetch on 2026-12-20. They are publisher documentation, not third-party video
tutorials, and they show no publication timestamp (footer copyright © 2026
Apple Inc.; the guide references Final Cut Pro version 13.0).

Blockers encountered while trying to collect multiple permitted tutorial
examples:

- **WebSearch**: returned an environment limitation message that live web
  search/network access is unavailable and produced no results list. No
  tutorial URLs, creators or timestamps could be collected through search.
- **Third-party pages**: earlier direct probes on 2026-12-20 hit DuckDuckGo
  CAPTCHA pages, irrelevant Bing results, HTTP 403 from Adobe help, HTTP 403
  from Mojeek, and a truncated YouTube footer that exposed neither creator
  metadata nor reliable timestamps.
- **Apple "Duck audio levels"**: the URL resolved and the publisher/date footer
  was visible, but the fetched document exposed only the table of contents
  (links to "Adjust volume", "Fade audio in and out", "Enhance audio") and no
  ducking instructions or settings.
- **No media playback/listening**: WebFetch returned page text only. No video
  tutorial, audio preview or human listening session was available; "heard"
  below is therefore explicitly *uncollected* unless stated as measured
  synthetic audio, and "seen" means fetched page text plus programmatic pixel
  or project checks, not human viewing of a video.

Consequently, every technique below has tutorial slots explicitly marked
uncollected; dialogue ducking and shot matching have official Apple guide
pages inspected, action cuts has an adjacent transitions page, and pause
compression, title legibility and local repair have no permitted tutorial
example that could be inspected. Each lesson still has a complete rebuild on
owned synthetic material.

## 1. Dialogue ducking

### Tutorial evidence inspected

**Source A — "Adjust volume in Final Cut Pro for Mac"**

- URL: https://support.apple.com/guide/final-cut-pro/adjust-volume-verc1fabb77/mac
- Creator/publisher: Apple Inc. (Final Cut Pro User Guide for Mac)
- Timestamp: none shown; footer "Copyright © 2026 Apple Inc."
- Visible settings: timeline volume line drag (live dB value, slopes between
  keyframes); Modify > Adjust Volume > Up/Down (Control-Plus/Minus, ±1 dB
  steps); Absolute (Control-Option-L, one dB value across selection and deletes
  keyframes); Relative (Control-L, shifts volume keeping fades/keyframes);
  Silence (−∞); Reset (0 dB); Audio inspector Volume field and slider; Range
  Selection (R) then dragging the timeline volume control or choosing Silence
  creates automatic keyframes at adjustment points inside the range.
- Input conditions: selected audio clips or video clips with audio; multi-clip
  inspector changes are absolute via field and relative via slider; audio
  meters kept below peak; no numeric minimum/maximum volume range is stated
  beyond the ±1 dB step size.
- What was heard/seen: page text only; no audio heard, no UI operated.
- What remains inferred: how FCP's automatic range keyframes compare
  perceptually to OpenScissors' explicit lead/attack/hold/release envelope, and
  whether real dialogue suffers pumping with specific music beds.

**Source B — "Enhance audio in Final Cut Pro for Mac"**

- URL: https://support.apple.com/guide/final-cut-pro/enhance-audio-verc1fab873/mac
- Creator/publisher: Apple Inc. (Final Cut Pro User Guide for Mac)
- Timestamp: none shown; footer "Copyright © 2026 Apple Inc."
- Visible settings: enhancement types Equalization, Voice Isolation, Loudness,
  Background Noise Removal, Hum Removal; Analyze Audio "Fix audio problems" at
  import fixes only severe problems while moderate problems show a yellow
  warning; green checkmark means analyzed/adjusted, blue checkbox means
  applied, yellow warning triangle can appear when unchecked; Equalization
  presets/Controls; Voice Isolation Amount slider (warning: using it on several
  simultaneous components may garble audio); Loudness Amount and Uniformity
  sliders; Noise Removal Amount percentage; Hum Removal 50 Hz or 60 Hz;
  Show controls from the Audio Analysis bar. No numeric slider ranges shown.
- Input conditions: select an audio clip or a video clip with audio; enhancement
  applies at component level, so individual components of dual-mono clips can be
  selected; enhancement controls target cleanup/loudness, not ducking,
  auto-ducking, volume keyframes or audio roles.
- What was heard/seen: page text only; no audio heard, no UI operated.
- What remains inferred: how Voice Isolation and Loudness Amount/Uniformity
  behave on overlapping speech or noise-only beds; the page states no objective
  quality threshold.

**Source C — "Duck audio levels in Final Cut Pro for Mac" (slot uncollected)**

- URL: https://support.apple.com/guide/final-cut-pro/duck-audio-levels-ver4d4e7a21/mac
- Creator/publisher: Apple Inc. (footer copyright © 2026 Apple Inc.)
- Timestamp: none shown.
- Visible settings/input conditions: uncollected — the page returned only the
  contents list, with no ducking instructions.
- What was heard/seen: nothing relevant beyond publisher/footer and contents
  links ("Adjust volume", "Fade audio in and out", "Enhance audio").
- What remains inferred: any UI-specific ducking controls or presets.

**Third-party video tutorials**: uncollected (see blockers above).

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
  (synthetic tone-based interview shoot; no real voices).
- Components and settings: `audio.duck` on voice/music roles with
  `lead_ms=100`, `attack_ms=80`, `reduction_db=8.0`, `hold_ms=250`,
  `release_ms=600` in the draft; reference uses `reduction_db=11.0`,
  `hold_ms=300`, `release_ms=380`. Speech regions come from deterministic word
  observations (`[3/8, 31/24]` and `[11/6, 11/4]` timeline seconds in the 4 s
  cut).
- Measured evidence: draft produced 6 music gain keys with
  `ducked_gain_db=-8.0`, `first_gain_db=0.0`, `fallback=false`; the revised
  render audio RMS was 0.088446 with minimum 0.1 s window RMS 0.087914 and 0
  silent windows (sample count 140288). Audio stayed covered with no gaps and
  0.0 frames of sync drift. `examples/tune_calibration.py` separately promoted a
  synthetic-calibrated `audio.duck` preset at 11 dB / 300 ms hold / 400 ms
  release with rollback and failure evidence (see `docs/RUSHES.md`).
- Related synthetic check: `audio.cleanup`, `audio.deess` and `audio.leveling`
  examples were planned and committed on the shared synthetic fixture in
  `examples/catalog_evidence.py` (see `docs/CATALOG_EVIDENCE.md`).
- What remains unverified: human listening, speech intelligibility in a real
  room, and musical taste on real program audio.

## 2. Pause compression

### Tutorial evidence inspected

- Tutorial examples: **uncollected**. No permitted tutorial page describing
  pause compression/breath tightening was accessible through the blockers
  above. URL, creator, timestamp, visible settings, input conditions and
  heard/seen media are all uncollected rather than guessed.
- What remains inferred: perception of clipped consonants, breath edges and
  natural pacing after cutting silence in real speech; how much handle and
  fade time different editors prefer for different speakers/microphones.

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
- Component and settings: `dialogue.pause_compress` on V1/A1 using word
  observations: `min_pause_ms=250`, `target_pause_ms=150`, `handle_ms=50`,
  `fade_ms=15`, `compress_speaker_handoffs=false`, `respect_markers=true`.
- Measured evidence (4 s): 3 pauses found, 2 compressed, 26 frames removed across
  `[19, 32)` and `[67, 80)`, with 1 pause intentionally skipped as
  `speaker_handoff`; `fallback=false`, `observation_kind="word"`. Timeline
  compression preserved audio coverage (no gaps/overlaps) and 0.0 frames sync
  drift. During fixture construction, leaving the default
  `compress_speaker_handoffs=true` created an unwanted cut at the speaker
  handoff `[23,25)` in the 2 s fixture; setting it false kept the turn intact.
- What remains inferred: actual consonant/breath clipping and the listener
  experience of the 15 ms edge fades; the synthetic tone has no consonants.

## 3. Shot matching

### Tutorial evidence inspected

**Source — "Match color between clips in the timeline in Final Cut Pro for Mac"**

- URL: https://support.apple.com/guide/final-cut-pro/match-color-between-clips-in-the-timeline-verbbd35b3e/mac
- Creator/publisher: Apple Inc. (Final Cut Pro User Guide for Mac)
- Timestamp: none shown; footer "Copyright © 2026 Apple Inc."
- Visible settings: select target clip, position playhead, invoke Match Color
  via Modify > Match Color (Option-Command-M), Enhancements pop-up below the
  viewer, Add Correction in the Color inspector, or dragging the effect from
  the Effects browser; skim a reference clip/frame and click to preview; Apply
  Match; Choose Source in the Color inspector; refinement controls under Light
  (Exposure, Contrast, Brightness, Highlights, Black Point, Shadows, Super
  Highlights), Color (Saturation, Highlights Warmth/Tint, Midtones
  Warmth/Tint, Shadows Warmth/Tint) and Mix (blend original and adjusted);
  disable via Match Color checkbox in Color inspector or Effects section of
  Video inspector.
- Input conditions and limitations: Modify > Match Color or the Enhancements
  pop-up replaces any existing Match Color effects on the clip, while dragging
  it in or adding from the Color inspector adds another adjustment; copy the
  effect to other clips for a shared match; a still image can be imported as a
  reference; the page states no source/target media capability requirements
  beyond selecting clips and frames.
- What was heard/seen: page text only; no footage viewed.
- What remains inferred: perceptual match on skin tones, mixed lighting,
  clipped highlights and moving subjects; how a single reference frame
  generalizes across a shot.

**Third-party video tutorials**: uncollected (blockers above).

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
- Components and settings: two `color.match` instances on V1 with
  `sample_frames=3`, exposure/balance/saturation matching enabled and strengths
  `1.0` in the draft; reference lowers only `saturation_strength` to `0.75`.
- Measured evidence (4 s): harbor reference `v_harbor_host` mean luma 0.381276
  matched against target `v_harbor_broll` luma 0.448661; studio reference
  `v_studio_guest` luma 0.410752 against target `v_studio_broll` luma 0.473933.
  Exclusions dropped 1848 clipped pixels from the harbor reference sample;
  `color.match` reported `target_count=1` and empty `clamped` on both
  instances. The revision's reference correction list includes both saturation
  strength changes. Shot speaker coverage and sync stayed intact (0.0 frames
  drift).
- What remains inferred: real-camera white balance drift, lens vignetting,
  skin-tone preference and the aesthetic choice of saturation strength 0.75
  versus 1.0; the synthetic fixture is flat saturated color patches.

## 4. Action cuts

### Tutorial evidence inspected

**Source — "Intro to transitions in Final Cut Pro for Mac" (adjacent reference;
not an action-cut detection tutorial)**

- URL: https://support.apple.com/guide/final-cut-pro/intro-to-transitions-ver2833f6b2/mac
- Creator/publisher: Apple Inc. (Final Cut Pro User Guide for Mac)
- Timestamp: none shown; footer "Copyright © 2026 Apple Inc."
- Visible settings: names fades, cross dissolves, wipes and audio-only
  transitions (fade-in, fade-out, crossfade); states that a transition replaces
  one shot with another over a specified period; no numeric duration range or
  specific controls are listed.
- Input conditions: when a video clip has attached audio and a transition is
  added, a crossfade is automatically applied to the audio; if audio is
  detached or expanded from the video, no crossfade is added.
- What was heard/seen: page text only; no transition playback.
- What remains inferred: action-peak detection itself; how to choose cut points
  on real motion (footsteps, gestures, impacts), and whether an audio crossfade
  is desirable across hard action cuts.

**Action-specific tutorials (cutting on action)**: uncollected (blockers
above).

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
- Component and settings: `rhythm.action_match` on V1 with
  `search_frames=8`, `min_motion=0.002` and explicit action timeline frames
  `[24, 48, 72]`; the geometry places the designed action peak at frame 52.
- Measured evidence (4 s): `cut_count=3`, `matched_count=3`,
  `applied_count=1`, `fallback=false`; cut 24 delta 0 and cut 72 delta 0 stayed
  aligned, cut 48 moved 4 frames to target cut 52 (`applied=true`). After the
  roll, V1 shots were `[0,19)`, `[19,39)`, `[39,54)`, `[54,70)`; audio coverage
  stayed intact with 0.0 frames sync drift. The scripted revision did not undo
  the action roll.
- What remains inferred: motion-peak quality and frame-accurate action matching
  on real footage; the synthetic fixture's action cue is a deterministically
  moving white box, not human motion.

## 5. Title legibility

### Tutorial evidence inspected

- Tutorial examples: **uncollected**. No permitted tutorial page for title
  design/legibility was accessible through the blockers above. URL, creator,
  timestamp, visible settings, input conditions and heard/seen media are
  uncollected.
- What remains inferred: contrast and readability over real footage, safe
  margins at different aspect ratios, font fallback appearance, and whether
  fade/slide duration reads comfortably at 24 fps.

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
- Components and settings: `graphics.opening_title` (title "Harbor & Studio",
  subtitle "Two voices, one cut", kicker "SYNTHETIC RUSHES BRIEF") and
  `graphics.lower_third` (name "Dr. Ivo Chen", role "Visiting Guest") applied
  through `Store.commit_component`.
- Measured evidence (4 s): opening title span `[0, 19)`, 3 lines, 6 keys,
  `fade_frames=3`, `fallback=false`, `fade_fits_span=true`; lower third span
  `[39, 54)`, 2 lines, 6 keys, `fade_frames=3`, `fallback=false`,
  `fade_fits_span=true`. The scripted revision corrected opening title
  `fade_frames 3→2`, `scale_start 0.94→0.98`, and lower third
  `fade_frames 3→2`, `slide_distance 0.18→0.12`, `slide_frames 5→4`. Text
  content, line counts and spans were verified from metadata; the rendered 4 s
  MP4 exists for inspection. No human legibility rating was collected.
- Component failure mode found: `fade_frames=1` raises a duplicate-keyframe
  validation error because the fade-out key collides with the fade-in end key
  at `span.length - 1`; the fixture derives fade 0 or at least 2.
- What remains inferred: perceived legibility, caption/title collision on real
  footage, and actual font rendering/contrast; no OCR or contrast measurement
  was asserted beyond metadata and render existence.

## 6. Local repair

### Tutorial evidence inspected

- Tutorial examples: **uncollected**. No permitted tutorial page for local
  object/artifact repair was accessible through the blockers above. URL,
  creator, timestamp, visible settings, input conditions and heard/seen media
  are uncollected.
- What remains inferred: how a simple patch mask compares with real foreground
  occlusion/cloning on textured footage, whether feather 0.12 is preferable on
  real edges, and temporal continuity across moving shots.

### Rebuild on owned synthetic material

- Command: `python examples/rushes_cut.py demo/rushes-cut --seconds 4 --render --overwrite`
- Synthetic defect: `harbor_host_a_take1` carries a magenta rectangle at
  `[10, 8, 44, 14]`; the logger flags it as `burned_in_label` with severity
  `repair` and records the bbox.
- Repair build: an ordinary V2 solid-color asset `repair_patch_blue` (matched to
  the harbor frame color) and an editable `Clip` on V2 with a rectangle `Mask`
  computed from the logged bbox padded by 3 px: `x=0.164062`, `y=0.134259`,
  `width=0.260417`, `height=0.185185`, `invert=false`, `action="clip"`,
  `radius=12`; draft `feather=0.06`, reference `feather=0.12`.
- Measured evidence (4 s): the evaluation recorded the repair mask as present
  and listed `picture/mask/feather 0.06→0.12` among the 11 revisions. The
  rendered first-cut and revised outputs were decoded every sixth frame and
  scanned in the logged artifact region: `magenta_pixels_in_artifact_region=0`,
  `artifact_visible=false` for both files (the draft already carried the patch;
  the reference difference is its mask feather). No unpatched render was
  exported.
- What remains inferred: patch appearance over real texture/bokeh and motion,
  and whether local repair or reshooting is editorially preferable; human
  inspection of the rendered mock is uncollected.

## What is measured versus inferred

Measured on synthetic material: deterministic media hashes and technical
logs; exclusion reasons; component plans/commits and metadata; source/audio
sync drift; rendered-audio RMS windows; rendered artifact-pixel scans; edit
revision counts and scripted timing; tuning decision counts and promoted
preset rollback files. Inferred or uncollected: human listening/viewing,
real-footage behavior, aesthetic preference, and all third-party video tutorial
metadata blocked by the environment.
