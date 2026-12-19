---
name: revising-locked-cut
kind: task
title: Revising a locked cut
summary: Make targeted revisions to a protected edit—dialogue, keys, captions or music—while preserving overrides, reporting conflicts and leaving an editable result.
tags: [revision, protected, overrides, collaboration, delivery]
---
# Revising a locked cut

1. Read the current revision and inspect protected ranges, locked tracks,
   component instances and live overrides (`query kind="instances"`,
   `project`, `sequence`). Never discard a lock or manual adjustment silently.
2. Plan the smallest valid change for the named track/range. Pass
   `expected_revision`; on `revision_conflict`, re-read and replan. Submit
   multi-track edits that belong to one editorial action as one atomic batch.
3. If an operation would change protected coverage, reject it or propose an
   explicit unlock/protect change for the editor to approve. When moving a cut
   with linked score/beat/caption anchors, show conflicting anchors and
   candidate reflows before applying; leaving a conflict unresolved is valid.
4. Preserve manual overrides on generated fields. Reapply components to update
   unmodified owned fields; use `reset` only on explicit paths when the editor
   chooses the new generated value. Detach keeps ordinary clips/keys/media;
   delete restores owned objects only when unmodified and unreferenced.
5. Consider cache and media effects: changed inputs invalidate only affected
   preview regions, child bakes and analysis matching the changed fingerprint.
   Keep generated media content-addressed and out of undo duplication.
6. Serve or render the revision, report every manual override retained,
   fallback applied, protected conflict and lossy translation, and state how to
   revert (`undo`, reset paths, branch compare). Verify on a second machine or
   independent editor when delivering a portable project: all media external,
   paths relative or relinked, and complete edit reproducible without rerunning
   scripts or models.
