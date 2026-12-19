---
name: orchestrating-phrase
kind: task
title: Orchestrating a phrase
summary: Map musical intent to patch-specific performance controls, keep editable candidates and flag unavailable articulations with substitutes.
tags: [scoring, orchestration, articulation, performance, instruments]
---
# Orchestrating a phrase

1. Inspect the phrase's notes, rests, dynamics, breath/bow constraints, phrase
   contour and register. Preserve intentional dissonances and silences; do not
   "fix" them into generic harmony.
2. Generate several editable candidates rather than one final answer. Provide
   optional range, voice-leading, breath, bowing and density hints on request.
   For each voice, write performance events (timing offsets, velocity,
   articulations, expression/CC curves, pedal, tuning, bends) with repeatable
   seed for humanization.
3. Map intent to patch-specific controls: for example a connected violin
   phrase uses slur/legato with overlapping notes and an expression curve,
   while short accents switch to spiccato. Let performers override bow changes,
   vibrato and timing as performance values separate from the score.
4. Resolve instruments through the indexed library by stable ID, version,
   checksum, family, range/transposition/tuning, articulations, controller map,
   velocity layers, round robins, dependencies and resource budget. Preview
   dry and in context. Keep score, performance and render plan separate so a
   new arrangement can preserve a hand-played phrase and regenerate only
   selected bars/voices.
5. If an articulation or sample mapping is unavailable, flag it, audition a
   documented substitute and report missing mappings; keep a frozen stem so a
   machine without the plugin/instrument can still play or deliver the work.
   Ship only cleared assets; record engine/sample/preset/demo/output
   permissions separately.

Fallback: on missing instrument pack or plugin, retain the editable score and
performance, render a substitute or frozen stem explicitly labeled, and
provide relinking instructions.
