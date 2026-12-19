# audio.deess

Reduce sibilance on dialogue tracks by enabling the `Mix` de-esser and applying a
high-shelf attenuation (8 kHz) on top of each track's original EQ baseline. The
low-shelf and presence bands are preserved unchanged, as are all other mix
settings such as gain, gain keys, pan, high-pass, denoise, compression, limiter,
fades and sidechain routing.

## When to use

- Harsh `s`, `sh`, `ch` or `z` consonants on close-miked dialogue.
- You want a reversible, editable de-essing layer on the track bus.
- The track has existing low or mid EQ shaping that must remain intact.

## Contraindications and alternatives

- Broad high-frequency harshness or noisy cymbals may be better handled with EQ
  in `audio.cleanup` or a dedicated source repair; this component cuts the 8 kHz
  shelf and enables the built-in de-esser only.
- Locked tracks are skipped with a fallback hint. Unlock the track or select a
  different track before applying.
- Repeated updates layer the attenuation onto the original EQ baseline, not the
  previously generated value, so changing `attenuation_db` does not compound.
  The high shelf is clamped at -24 dB.

## Repair and ownership

- Still harsh: increase `attenuation_db` or reduce the source brightness.
- Lisping or dull dialogue: decrease `attenuation_db`.
- Manually edit `mix/deess` or `mix/eq` after applying. Reapplying reports manual
  changes as overrides and preserves them; reset restores generated values and
  delete restores the original baseline values.

## Useful optional inspections

- `inspect listen --solo <track>` to hear sibilance treatment in isolation.
- `inspect measure` to compare overall loudness and spectral balance.
- `inspect plan` to inspect the resulting `Mix` settings before rendering.
