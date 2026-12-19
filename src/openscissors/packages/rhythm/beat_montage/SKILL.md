# rhythm.beat_montage

Create a beat-cut montage on a dedicated video track from source assets and a
sorted beat grid. Each shot spans `beats_per_shot` beat intervals; sources are
cycled in order and each shot receives an exact rational source cursor so
repeated use of the same recording advances instead of repeating frames. Clips
are ordinary video clips with cover fitting, placed on an owned `Montage`
track (or a track named by the `montage`/`target`/`overlay` role).

## Beats and sources

Beats come from explicit `inputs.beats` timeline frames, from stored instance
metadata on update, or from local beat observations mapped through audio track
clips. If fewer than two beats resolve, the component creates no clips, emits
a fallback hint and returns beat-analysis tasks for recorded audio assets.
Sources are asset IDs or objects `{asset, source_in, source_in_frames, label}`;
media assets shorter than a beat interval fail clearly, and source cursors wrap
to their original in-point when exhausted. Use `start_beat_index`, `max_shots`
and `min_shot_frames` to shape the selection.

## Ownership and repair

The component owns the overlay track only when it creates it and owns every
field of its generated clips. Editing a clip marks an override on reapply;
reset regenerates it. Deleting or detaching removes generated clips and any
owned empty track while preserving manually modified clips and reference
guards. Detaching keeps the assembled montage as standalone editable clips.
