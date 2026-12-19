---
name: craft-motion
kind: craft
title: Motion and transitions craft
summary: Use keyframes, easing, springs, speed ramps, motivated transitions and graphics timing to direct attention without fighting edits.
tags: [motion, keyframes, easing, transitions, ramps, graphics]
---
# Motion craft

## Timing and keys

Keys live in clip-local integer frames. The starting key selects easing for
its outgoing segment: linear, hold, smooth, in, out, in-out, cubic Bézier or a
spring. Springs simulate one interval in seconds with pinned endpoints;
position may overshoot while opacity clamps to 0–1. Match key durations to the
cut or beat and avoid putting the last key beyond the clip's visible end.

For simple movement, ease-out into rest; for cuts into motion, hold velocity
across the incoming or outgoing handle. Use hold keys for discrete state and
cubic Bézier curves for branded motion signatures. Keep manual animation
curves protected when components reapply.

## Speed ramps

`motion.ramp` fits piecewise-linear speed curves between beat knots. Choose
source-extent or output-length preservation explicitly. Keep speed positive for
forward playback; split clips at direction changes. Audio uses pitch-preserving
tempo stages and may approximate ramps in short sections, so check sync after
large ramps. Confirm handles and adjacent clips if the ramp changes duration
with ripple.

## Transitions and continuity

`dissolve.motion` blends in linear light across a cut and preserves timing and
master audio. Other transitions add specific energy: `transitions.dip_to_color`
for chapter/time jumps, `transitions.luma_reveal` for builds,
`transitions.directional_wipe` and `transitions.whip_pan` for movement,
`transitions.foreground_occlusion` for natural hidden cuts. Each needs source
handles; review shortened/skipped fallbacks. Motivate transitions with action,
gesture, sound or beat—do not cover a key action beat.

`rhythm.action_match` shifts cut candidates to nearby action peaks only within
declared reach; inspect shifted cuts so dialogue or continuity doesn't jump.
`rhythm.still_push_pull` gives stills subtle parallax-free scale motion;
`rhythm.subject_follow` and `rhythm.tracked_label` rely on tracking with
loss fallbacks and editable mask/label keys.

## Graphics and layout motion

Opening titles, lower thirds, chapter cards and rolling credits combine slide,
fade and scale keys with owned graphics tracks. Keep motion within safe areas
at every key, not only the final frame. Tracked labels need smoothing and a
clear behavior on occlusion. Data counters interpolate between steps; verify
formatting at intermediate values and endpoints.

## Inspect

Preview ranges around every transition and first/last animated frame. Check
motion blur, alpha edges and text legibility during moves. If a transition
feels noisy, shorten it or choose a cut rather than stacking motion effects.
