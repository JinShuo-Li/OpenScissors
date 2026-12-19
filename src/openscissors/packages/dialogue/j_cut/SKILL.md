# dialogue.j_cut

A J-cut lets the incoming scene's audio start before its picture cut. This
component finds adjacent video cuts and matching adjacent audio cuts on the
selected video and audio tracks, then trims the audio pair earlier together.
The video track is never changed and audio stays continuous across the cut.

## Inputs and handles

Select one video track and one audio track, either with roles `video` and
`audio` or by selecting both tracks. Optionally narrow the work with a
timeline range. The incoming audio clip needs source pre-roll handles equal to
`frames`; the outgoing audio clip must keep at least one frame. When handles
are shorter, `allow_shorter` applies the longest feasible lead and reports a
fallback hint; with `allow_shorter=false` the cut is skipped with the exact
suggested frame count.

## Repair and inspection

Protected ranges overlapping an audio lead are skipped. Listen across each
new joint and inspect the timeline plan; adjust `frames` or clip source
handles, then reapply. Detaching keeps the new audio cuts; deleting restores
the original audio clip bounds and source offsets. The L-cut component is the
opposite operation for outgoing audio tails.
