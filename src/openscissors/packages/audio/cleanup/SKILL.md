# audio.cleanup

Clean spoken production sound on one or more audio tracks by updating editable
`Mix` settings: a high-pass filter against rumble and handling noise, spectral
denoise against steady hiss, and optional gentle low, presence and high-shelf EQ.
Every other track mix field (static gain, gain keys, pan, compressor, limiter,
fades, de-esser and duck sidechain settings) is preserved.

## When to use

- Dialogue recorded in a noisy room, on a lavalier or with low-frequency boom.
- You want a reusable, adjustable cleanup layer rather than destructive source
  processing; later updates or deletes restore the original mix values.
- Tracks with existing unique high-pass settings: the component never lowers an
  already higher cut-off, and EQ deltas are layered onto the original baseline
  so repeated updates do not double-apply them.

## Contraindications and alternatives

- Strong isolated noise, clicks or reverb require dedicated repair or a better
  take; denoise alone will not rescue unusable audio. Prefer `audio.deess` for
  sibilance and `audio.mastering` for sequence-level loudness.
- Locked tracks are skipped with a fallback hint. Unlock the track or select a
  different one before applying.
- Music beds usually need gentler filtering than dialogue; select the voice
  track explicitly rather than leaving all audio tracks selected.

## Repair and ownership

- Muffled dialogue: lower `highpass_hz` or add a little `presence_eq_db`.
- Harsh or lispy result: reduce `denoise` or lower `high_eq_db`.
- Manually edit `mix/highpass`, `mix/denoise` or `mix/eq` after applying.
  Reapplying reports manual changes as overrides and preserves them; reset
  restores generated values and delete restores the original baseline values.

## Useful optional inspections

- `inspect listen --solo <track>` to judge noise reduction and tonal balance.
- `inspect measure` to check loudness and spectral balance.
- `inspect plan` to inspect the resulting `Mix` settings before rendering.
