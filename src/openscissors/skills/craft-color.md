---
name: craft-color
kind: craft
title: Color craft guidance
summary: Set up grading intent, shot matching, backlight correction, texture layers and scope checks before judging pixels.
tags: [color, grade, scopes, texture]
---
# Color craft

## Set the intent first

Decide whether the job is correction (match cameras, fix exposure/backlight),
look development (contrast, halation, diffusion, grain) or evidence
presentation (keep conditions comparable). Never apply a look before basic
exposure and white balance are sane.

The working image is 8-bit SDR. Convert camera Log/HDR to the intended working
space before grading; input transfer tags are metadata only. Use normalized
curves with strictly increasing inputs, and place `curve` before per-channel
red/green/blue curves.

## Correction order

1. `color.match` estimates exposure, neutral RGB gain and saturation from a
   reference patch. Choose a neutral/known patch, exclude logos or clipping,
   and check that reference and target share similar lighting intent.
2. `color.backlit_face` corrects a masked face region when a subject is
   underexposed against a bright background. It prefers a local feathered mask
   grade; if an existing mask or crop prevents local work it falls back to a
   global correction and reports why. Inspect skin tones before accepting.
3. Use `color.film_contrast` for a controlled S-curve and highlight roll-off.
   Protect undersaturated skin and avoid crushing shadow detail already
   limited in 8-bit; monotonic existing curves are preserved.
4. Add texture only as needed: `color.soft_diffusion` for highlight bloom and
   softer skin, `color.halation` for red/orange highlight fringe, `color.grain`
   for deterministic per-clip grain. Each adds processing cost and can fight
   compression.

## Inspect and repair

Run `inspect scopes scopes.png --range START END` to review luma waveform,
vectorscope and RGB parade. Check facial skin values, clipped highlights,
shadow noise and shot-to-shot consistency across cuts. Use before/after stills
from the same frame. If a match looks wrong, adjust the reference region or
clamp values reported by the builder rather than stacking another global
correction.

## Fallbacks and limits

- Backlit correction needs a subject region or sampled frame; missing media
  yields task/fallback hints, not a guessed grade.
- Existing masks or crops may force global fallback; inspect the report.
- Grain is deterministic for a clip/seed; changing seed changes render
  invalidation.
- Real camera log/HDR management and display calibration remain separate from
  8-bit SDR grading.
