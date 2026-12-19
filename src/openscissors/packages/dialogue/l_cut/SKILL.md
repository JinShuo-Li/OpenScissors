# dialogue.l_cut

An L-cut lets the outgoing scene's audio continue after the picture cuts to
the next shot. This component finds matching adjacent video and audio cuts on
one selected video track and one selected audio track, then trims the audio
pair later together. The video track is untouched and the overall duration
stays the same when both sides of the cut are trimmed together.

## Inputs and handles

Use roles `video` and `audio` or select both tracks; optionally narrow work with
a timeline range. The outgoing audio clip needs source tail handles equal to
`frames` and the incoming audio clip must keep at least one frame. With short
handles, `allow_shorter=true` applies the longest feasible tail and reports a
fallback hint; `allow_shorter=false` skips the cut with the exact suggestion.

## Repair and inspection

Protected ranges overlapping an audio tail are skipped with a hint. Listen
across each joint and inspect the plan or handles; adjust `frames`, handles or
source offsets and reapply. Manually edited audio clips are preserved on
reapply as overrides. Detaching keeps the new bounds; deleting restores the
original clip bounds and source offsets. Use `dialogue.j_cut` for the opposite
audio lead.
