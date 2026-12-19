# dialogue.alternate_take

Use this component to swap a selected performance for an alternate take
without disturbing the edit structure. Each selected clip keeps its timeline
slot and all other picture, transition and mix settings; only the asset and
source offset change.

## Inputs

Provide one alternate take per selected clip in `inputs.takes` (or
`inputs.take` / `inputs.alternate` for one clip). A take is either an asset
ID string or an object with `asset`, an optional `offset_ms` for audio or
action sync, and an optional `label`. A global `offset_ms` parameter shifts
every take. Select target clips through `selection.clips`, a track, or a
`target` role, and choose `inputs.kind` (`video` by default or `audio`).

## Failure handling

Unknown assets, missing track streams, offsets that move before source zero
and takes shorter than the slot fail explicitly instead of silently cutting
the performance. Trim the slot or supply a longer take. Preview candidates
with `inspect compare` before committing to an edit.

## Ownership and repair

Manual changes to the replaced clip's picture, mix or transition survive
reapplies. Editing `source_in` or the asset by hand is reported as an
override; reset the field or instance to regenerate. Deleting the instance
restores the original take.
