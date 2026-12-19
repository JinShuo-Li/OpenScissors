---
name: craft-sound
kind: craft
title: Sound and mix craft
summary: Keep dialogue intelligible and continuous, place editable automation, clean and level sources, shape music and verify loudness/true peak.
tags: [sound, audio, dialogue, ducking, loudness, mastering]
---
# Sound craft

## Preserve continuity

Audio is evaluated as one continuous graph across cuts, with boundaries
rounded on the absolute sample clock and speed ramps approximated in short
tempo stages. Keep a clean continuous master microphone path when picture is
switched or reframed. Protect manual `gain_keys`; component envelopes are
editable keys that multiply the signal without replacing manual gain.

## Dialogue

1. `audio.cleanup`: remove hum/noise conservatively. Over-processing creates
   metallic speech and hurts intelligibility; check quiet consonants after.
2. `audio.deess`: tame harsh sibilance before leveling/compression so the
   compressor isn't triggered by sibilance. Adjust reduction and frequency
   range by the actual voice; compare before/after on the worst phrase.
3. `audio.leveling`: even differences between speakers/takes. Slow attack and
   release preserve consonants and avoid pumping; don't use leveling as a
   master limiter.
4. Dialogue edits (`dialogue.tighten`, `pause_compress`, J/L cuts,
   `room_tone_bridge`) should preserve breaths, laughter, speaker handoffs and
   intentional pauses; use `alternate_take` to replace a flawed phrase rather
   than cutting words into clicky fragments.

## Music and ducking

- Use `audio.duck` with explicit speech regions for a deterministic editable
  gain envelope: start lead-in early, attack smoothly, hold and bridge short
  gaps, release without cutting musical phrasing. Clamp to media edges and
  flag a missing lead-in. Keep live sidechain only as a deliberate reactive
  option.
- Set music `gain_db`, fades and keys independently so an editor can revise the
  envelope. For music-led edits, layer `audio.shortening` at phrase boundaries
  and avoid abrupt loops; fade established phrases.
- `audio.mastering` belongs at the end of the chain on the master bus (or as a
  documented bus chain). Use the brand pack's loudness target as a starting
  point, not a replacement for listening.

## Inspection and delivery

- `inspect listen stem.wav --solo music` exports a real stem for review; check
  stems before and after nonlinear mastering and verify sum reconstruction
  where applicable.
- `inspect measure` reports integrated loudness, loudness range and true peak.
  Watch true peak overshoots after lossy encoding, pumping caused by dueling
  compressors, buried consonants, and music ducking that swallows musical
  phrases.
- Live monitoring should match gain on the monitor only; judge at the
  original playback level as well.
