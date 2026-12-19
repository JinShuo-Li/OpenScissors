---
name: porting-composition
kind: task
title: Porting a composition
summary: Inventory a Remotion TSX project, trust and inspect it explicitly, translate supported constructs into native layers and keep a live or frozen fallback.
tags: [motion, remotion, porting, native-scene, fallback]
---
# Porting a composition

1. Treat the TSX project, its assets and lockfile as untrusted local input.
   Only inspect or execute when the user explicitly requests it; never install
   or run a downloaded example as a side effect of opening a project or
   reading a manifest.
2. Inventory compositions and props without executing code where possible.
   When managed discovery is required, use an explicitly installed pinned
   runtime/worker, require trust for external projects, isolate file/network
   access and keep secrets out of the environment. Record the exact worker,
   Remotion package versions, entry point and environment diagnostics.
3. Decide execution mode per composition or subtree:
   - native: translate supported timing, layout, transforms, SVG, typography,
     captions, interpolation/springs/noise, media and data constructs into
     typed versioned scene records and editable layers with stable IDs;
   - managed: keep separable hooks, DOM measurements, shaders or third-party
     components live in the version-pinned worker;
   - frozen: bake alpha/audio/durable media with source fingerprint and a
     fallback for playback only when live execution isn't separable.
4. Emit a conversion report listing source references, translated fields,
   unsupported constructs, differences, timing/alpha/audio tests and stale
   render state. Native layers remain individually inspectable and patchable
   without rewriting TSX.
5. Revise through ordinary project records or update props and rebake. Keep
   original TSX, assets, lockfile and editable input props alongside durable
   content-addressed renders so the user can recover or replace a missing
   dependency explicitly.

Fallback: if Node/worker/browser is missing, retain the frozen render and
report the missing runtime; do not silently claim the composition is native or
fresh. If a construct requires arbitrary React hooks/DOM/shader/package code,
keep that subtree managed or render the enclosing composition rather than
guessing a visual conversion.
