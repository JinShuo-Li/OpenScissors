# audio.leveling

Level dialogue clips by measuring windowed RMS levels and writing sample-timed
`gain_keys` on each selected clip mix. Gains target `target_db`, clamp to
`min_gain_db..max_gain_db`, and leave windows at or below `gate_db` at unity
instead of boosting silence. Generated keys are merged with the clip's original
manual gain-key envelope using `merge_gain_envelopes`, so hand-authored
automation remains a separate additive layer.

## Data sources

1. **Precomputed levels (no decoding)** — pass `inputs.levels` mapping clip IDs
   to ordered points, for example:

   ```json
   {
     "levels": {
       "line": [
         {"frame": 0, "rms_db": -26.0},
         {"frame": 12, "rms_db": -10.0}
       ]
     }
   }
   ```

   Each point's `frame` is a timeline frame inside the clip; its gain key lands
   on the exact absolute sample boundary for that frame. Also accepted: a list
   of `{"clip": id, "frame": n, "rms_db": x}` points, a `{"clip": id, "points":
   [...]}` group object, or a dict of clip IDs to `{"points": [...]}` objects.
   Precomputed levels are persisted in instance metadata so updates and resets
   can reuse them without re-supplying inputs.

2. **Local decode** — when `inputs.levels` is omitted, media audio assets are
   decoded through FFmpeg and sampled in sliding windows of `window_ms` at
   `hop_ms` steps. Window keys are placed at exact timeline sample boundaries.

If a clip is on a locked track, is disabled, has no supplied points, or its
media cannot be decoded, that clip is skipped with a fallback hint and a
measurement task (`audio-levels`). Other selected clips still apply. Provide
precomputed `inputs.levels` when media is unavailable.

## Parameters and targets

- `target_db` defaults to -18 dBFS; keys are computed relative to clip source
  level. Existing clip static `gain_db`, track/master settings and other mix
  fields (pan, EQ, fades, filters) are preserved.
- `min_gain_db` / `max_gain_db` clamp generated gain; manual base keys are added
  on top of the generated layer.
- `gate_db` prevents noise-floor boost; gated windows emit unity generated gain.

## Repair and ownership

- Pumping or noisy gaps: widen `window_ms`/`hop_ms`, lower `max_gain_db`, raise
  `gate_db` or adjust `target_db`.
- Manually edit `mix/gain_keys` after applying. Reapplying reports the manual
  change as an override and preserves it; reset restores generated keys and
  delete restores the original manual key list exactly.

## Useful optional inspections

- `inspect listen --solo <track>` to check level consistency and room-noise
  pumping.
- `inspect measure` to verify program loudness after leveling.
- `inspect plan` to inspect generated keys and ownership paths.
