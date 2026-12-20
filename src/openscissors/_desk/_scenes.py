"""Scene, control, timeline, and hit-test operations for DeskSession."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from PIL import Image

from ..live import (
    LiveError,
    _copy,
    _json_range,
)
from ._constants import (
    DESK_CONTROLS_FORMAT,
    DESK_CONTROLS_PATCH_FORMAT,
    DESK_PROTOCOL,
    DESK_SCENES_FORMAT,
    DESK_SELECTION_FORMAT,
    DESK_STATE_FORMAT,
    DESK_TIMELINE_FORMAT,
)
from ._geometry import _finite, map_point


class _DeskScenesMixin:
    def desk_state(self) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        seq = self._require_sequence(project, self.sequence)
        with self._annotation_lock:
            annotations = self._read_annotations_file()
        with self._handoff_lock:
            handoffs = self._read_handoffs_file()
        candidates = list(self._candidates.values())
        shared = sum(1 for item in annotations if item.get("shared"))
        open_candidates = sum(
            1 for item in candidates if item.get("status") == "open"
        )
        collaboration = self._collaboration_summary()
        return {
            "format": DESK_STATE_FORMAT,
            "protocol": DESK_PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": self.sequence,
            "sequences": [item.id for item in project.sequences],
            "duration_frames": seq.duration_frames,
            "frame_rate": str(seq.fps),
            "fps": float(seq.fps),
            "width": seq.width,
            "height": seq.height,
            "timecode": seq.timecode(0) if seq.duration_frames else None,
            "capabilities": {
                "monitor": True,
                "filmstrip": True,
                "waveform": True,
                "tracks": True,
                "zoom": True,
                "annotations": True,
                "shared_annotations": True,
                "candidates": True,
                "candidate_wipe": True,
                "handoff": True,
                "scenes": True,
                "controls": True,
                "scene_controls": True,
                "sse": True,
                "hot_reload": True,
                "collaboration": self.collab_broker is not None,
                "editing_independent": True,
                "loopback_only": True,
            },
            "endpoints": {
                "desk": "/api/desk/state",
                "timeline": "/api/desk/timeline",
                "selection": "/api/desk/selection",
                "waveform": "/api/desk/waveform",
                "filmstrip": "/api/desk/filmstrip",
                "filmstrip_image": "/api/desk/filmstrip.png",
                "annotations": "/api/desk/annotations",
                "candidates": "/api/desk/candidates",
                "candidate": "/api/desk/candidates/{id}",
                "candidate_media": "/api/desk/candidates/{id}/media",
                "handoff": "/api/desk/handoff",
                "scenes": "/api/desk/scenes",
                "controls": "/api/desk/controls",
                "events": "/api/events",
                "index": "/api/index",
                "manifest": "/api/manifest",
                "render": "/api/render",
                "media": "/api/media",
                "frame": "/api/frame/{frame}",
                "thumbnail": "/api/thumbnail/{frame}",
                "render_events": "/api/events",
                "collaboration_state": collaboration["state_url"],
                "collaboration_submit": collaboration["submit_url"],
                "collaboration_events": collaboration["events_url"],
            },
            "counts": {
                "annotations": len(annotations),
                "local_annotations": len(annotations) - shared,
                "shared_annotations": shared,
                "candidates": len(candidates),
                "open_candidates": open_candidates,
                "handoffs": len(handoffs),
            },
            "handoff_latest": _copy(handoffs[-1]) if handoffs else None,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "collaboration": collaboration,
            "security": {
                "host": "loopback-only",
                "path_scoping": "project-root",
                "annotations": "local-unless-shared",
                "external_assets": False,
            },
        }


    def _scene_path(self, scene) -> Path:
        if not isinstance(scene, str) or not scene:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a non-empty project-relative path",
            )
        if "\x00" in scene or "\\" in scene:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a project-relative POSIX path",
            )
        raw = Path(scene)
        if raw.is_absolute() or any(part == ".." for part in raw.parts):
            raise LiveError(
                403,
                "path_escape",
                "Scene path must stay inside the project root",
            )
        resolved = (self.root / raw).resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise LiveError(
                403,
                "path_escape",
                "Scene path must stay inside the project root",
            )
        if not resolved.is_file():
            raise LiveError(404, "scene_not_found", f"Scene not found: {scene}")
        return resolved


    def desk_scenes(self) -> dict:
        from ..scene.schema import SceneRegistry

        self.refresh()
        _, revision, digest = self._snapshot()
        registry = SceneRegistry([self.root])
        rows = []
        for summary in registry.scan():
            item = summary.model_dump(mode="json")
            item["path"] = Path(item["path"]).as_posix()
            rows.append(item)
        folders: dict[str, list[str]] = {}
        for item in rows:
            if item.get("error") is None:
                folders.setdefault(item.get("folder", ""), []).append(item["id"])
        return {
            "ok": True,
            "format": DESK_SCENES_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "count": len(rows),
            "scenes": rows,
            "folders": {
                folder: sorted(ids) for folder, ids in sorted(folders.items())
            },
            "event_seq": self.hub.last_seq,
        }


    def desk_controls(self, scene) -> dict:
        from ..scene.patch import native_controls
        from ..scene.schema import canonical_scene_json, load_scene

        if not isinstance(scene, str) or not scene:
            raise LiveError(
                400, "invalid_query", "Query parameter scene is required"
            )
        path = self._scene_path(scene)
        self.refresh()
        _, revision, digest = self._snapshot()
        try:
            loaded = load_scene(path)
        except (ValueError, OSError) as exc:
            raise LiveError(
                400, "invalid_scene", f"Invalid scene in {scene}: {exc}"
            ) from exc
        canonical = canonical_scene_json(loaded)
        scene_digest = hashlib.sha256(canonical.encode("utf8")).hexdigest()
        relative = path.relative_to(self.root).as_posix()
        return {
            "ok": True,
            "format": DESK_CONTROLS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "scene": relative,
            "scene_path": relative,
            "scene_digest": scene_digest,
            "controls": native_controls(loaded),
            "document": json.loads(canonical),
            "event_seq": self.hub.last_seq,
        }


    def patch_scene_controls(self, body: dict) -> dict:
        from ..scene.patch import native_controls, patch_scene_many
        from ..scene.schema import canonical_scene_json, dump_scene, load_scene

        if not isinstance(body, dict):
            raise LiveError(
                400, "invalid_request", "request must be a JSON object"
            )
        allowed = {
            "scene",
            "patches",
            "dry_run",
            "expected_revision",
            "expected_scene_digest",
            "expected_digest",
        }
        unknown = sorted(set(body) - allowed)
        if unknown:
            raise LiveError(
                400,
                "invalid_request",
                "Unknown request field(s): " + ", ".join(unknown),
            )
        scene_value = body.get("scene")
        if not isinstance(scene_value, str) or not scene_value:
            raise LiveError(
                400,
                "invalid_scene",
                "scene must be a non-empty project-relative path",
            )
        path = self._scene_path(scene_value)
        patches = body.get("patches")
        if not isinstance(patches, dict) or not patches:
            raise LiveError(
                400, "invalid_request", "patches must be a non-empty JSON object"
            )
        for key in patches:
            if not isinstance(key, str) or not key:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Patch paths must be non-empty strings",
                )
        try:
            json.dumps(patches, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise LiveError(
                400,
                "invalid_value",
                "Patches must contain finite JSON values",
            ) from exc
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise LiveError(400, "invalid_request", "dry_run must be a boolean")
        expected_revision = body.get("expected_revision")
        if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
        ):
            raise LiveError(
                400, "invalid_request", "expected_revision must be an integer"
            )
        expected_scene_digest = body.get("expected_scene_digest")
        expected_digest_alias = body.get("expected_digest")
        if (
            expected_scene_digest is not None
            and expected_digest_alias is not None
            and expected_scene_digest != expected_digest_alias
        ):
            raise LiveError(
                400,
                "invalid_request",
                "expected_scene_digest and expected_digest must agree",
            )
        expected_digest = (
            expected_scene_digest
            if expected_scene_digest is not None
            else expected_digest_alias
        )
        if expected_digest is not None and (
            not isinstance(expected_digest, str) or not expected_digest
        ):
            raise LiveError(
                400,
                "invalid_request",
                "expected_scene_digest must be a non-empty string",
            )
        self.refresh()
        _, revision, project_digest = self._snapshot()
        if expected_revision is not None and expected_revision != revision:
            raise LiveError(
                409,
                "revision_conflict",
                f"Expected revision {expected_revision}, current revision is {revision}",
                details={
                    "expected_revision": expected_revision,
                    "current_revision": revision,
                    "reason": "expected_revision_mismatch",
                },
            )
        try:
            with FileLock(str(path) + ".lock", timeout=10):
                try:
                    loaded = load_scene(path)
                except (ValueError, OSError) as exc:
                    raise LiveError(
                        400,
                        "invalid_scene",
                        f"Invalid scene in {scene_value}: {exc}",
                    ) from exc
                canonical_before = canonical_scene_json(loaded)
                current_scene_digest = hashlib.sha256(
                    canonical_before.encode("utf8")
                ).hexdigest()
                if expected_digest is not None and expected_digest != current_scene_digest:
                    raise LiveError(
                        409,
                        "scene_conflict",
                        "Scene digest does not match the current scene",
                        details={
                            "expected_scene_digest": expected_digest,
                            "current_scene_digest": current_scene_digest,
                            "reason": "expected_scene_digest_mismatch",
                        },
                    )
                try:
                    patched = patch_scene_many(loaded, patches)
                except ValueError as exc:
                    raise LiveError(400, "invalid_patch", str(exc)) from exc
                changed = patched != loaded
                canonical_after = canonical_scene_json(patched)
                scene_digest = hashlib.sha256(
                    canonical_after.encode("utf8")
                ).hexdigest()
                written = changed and not dry_run
                if written:
                    try:
                        dump_scene(patched, path)
                    except OSError as exc:
                        raise LiveError(
                            500,
                            "storage_error",
                            f"Could not write scene: {exc}",
                        ) from exc
        except FileLockTimeout as exc:
            raise LiveError(
                409, "scene_locked", "Scene file is locked by another writer"
            ) from exc
        relative = path.relative_to(self.root).as_posix()
        return {
            "ok": True,
            "format": DESK_CONTROLS_PATCH_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": project_digest,
            "scene": relative,
            "scene_path": relative,
            "changed": changed,
            "dry_run": dry_run,
            "written": written,
            "patches": _copy(patches),
            "paths": list(patches),
            "current_scene_digest": current_scene_digest,
            "scene_digest": scene_digest,
            "controls": native_controls(patched),
            "document": json.loads(canonical_after),
            "event_seq": self.hub.last_seq,
        }


    def _clip_summary(self, project, seq, track, clip) -> dict:
        picture = clip.picture
        return {
            "id": clip.id,
            "track": track.id,
            "asset": clip.asset,
            "nested": clip.nested,
            "label": clip.id,
            "span": _json_range(clip.span),
            "enabled": clip.enabled,
            "locked": track.locked,
            "track_muted": track.muted,
            "source_in": str(clip.source_in),
            "source_in_seconds": float(clip.source_in),
            "rate": str(clip.rate),
            "end_rate": None if clip.end_rate is None else str(clip.end_rate),
            "picture": {
                "x": picture.x,
                "y": picture.y,
                "scale": picture.scale,
                "rotation": picture.rotation,
                "opacity": picture.opacity,
                "fit": picture.fit,
                "crop": [float(value) for value in picture.crop],
                "key_count": len(picture.keys),
                "key_channels": sorted({key.channel for key in picture.keys}),
            },
            "mix": {
                "gain_db": clip.mix.gain_db,
                "pan": clip.mix.pan,
                "fade_in": clip.mix.fade_in,
                "fade_out": clip.mix.fade_out,
                "gain_key_count": len(clip.mix.gain_keys),
            },
            "transition": (
                clip.transition.model_dump(mode="json")
                if clip.transition is not None
                else None
            ),
        }


    def desk_timeline(self, *, sequence: str | None = None) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        tracks = []
        for track in seq.tracks:
            clips = [
                self._clip_summary(project, seq, track, clip)
                for clip in track.clips
            ]
            tracks.append(
                {
                    "id": track.id,
                    "kind": track.kind,
                    "label": track.id,
                    "muted": track.muted,
                    "locked": track.locked,
                    "clip_count": len(clips),
                    "clips": clips,
                }
            )
        return {
            "format": DESK_TIMELINE_FORMAT,
            "protocol": DESK_PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "duration_frames": seq.duration_frames,
            "frame_rate": str(seq.fps),
            "fps": float(seq.fps),
            "width": seq.width,
            "height": seq.height,
            "background": seq.background,
            "tracks": tracks,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "cues": [cue.model_dump(mode="json") for cue in seq.cues],
            "styles": [style.name for style in seq.styles],
            "selections": [item.model_dump(mode="json") for item in seq.selections],
            "event_seq": self.hub.last_seq,
        }


    def _picture_settings_at(self, clip, frame: int | None) -> dict:
        picture = clip.picture
        local = 0
        if frame is not None and clip.span.start <= frame < clip.span.end:
            local = frame - clip.span.start
        return {
            "crop": tuple(float(value) for value in picture.crop),
            "rotation": float(picture.at("rotation", local, picture.rotation)),
            "scale": float(picture.at("scale", local, picture.scale)),
            "fit": picture.fit,
            "x": float(picture.at("x", local, picture.x)),
            "y": float(picture.at("y", local, picture.y)),
            "opacity": float(picture.at("opacity", local, picture.opacity)),
            "reframe": None,
        }


    def _clip_source_info(self, project, seq, clip) -> dict | None:
        if clip.nested:
            try:
                child = project.sequence(clip.asset)
            except ValueError:
                return None
            return {
                "width": child.width,
                "height": child.height,
                "kind": "nested",
                "asset": clip.asset,
            }
        try:
            asset = project.asset(clip.asset)
        except ValueError:
            return None
        if asset.kind == "media":
            width, height = asset.info.width, asset.info.height
            if width and height:
                return {
                    "width": int(width),
                    "height": int(height),
                    "kind": "media",
                    "asset": clip.asset,
                }
            return None
        if asset.kind == "image":
            width, height = asset.info.width, asset.info.height
            if not (width and height) and asset.path:
                try:
                    path = (self.root / asset.path).resolve(strict=True)
                    if path.is_relative_to(self.root):
                        with Image.open(path) as image:
                            width, height = image.size
                except Exception:
                    width, height = None, None
            if width and height:
                return {
                    "width": int(width),
                    "height": int(height),
                    "kind": "image",
                    "asset": clip.asset,
                }
            return None
        return {
            "width": seq.width,
            "height": seq.height,
            "kind": asset.kind,
            "asset": clip.asset,
        }


    def _active_clip(self, seq, track, frame: int):
        for clip in track.clips:
            if clip.span.start <= frame < clip.span.end:
                return clip
        return None


    def _topmost_active(self, seq, frame: int, kind: str = "video"):
        for track in reversed(seq.tracks):
            if track.kind != kind or track.muted:
                continue
            for clip in track.clips:
                if clip.enabled and clip.span.start <= frame < clip.span.end:
                    return track, clip
        return None


    def _hit_clip(self, project, seq, frame: int, x: float, y: float):
        for track in reversed(seq.tracks):
            if track.kind != "video" or track.muted:
                continue
            for clip in track.clips:
                if not clip.enabled or not clip.span.start <= frame < clip.span.end:
                    continue
                settings = self._picture_settings_at(clip, frame)
                if settings["opacity"] <= 0:
                    continue
                info = self._clip_source_info(project, seq, clip)
                source_size = (
                    (info["width"], info["height"])
                    if info is not None
                    else (seq.width, seq.height)
                )
                try:
                    source_x, source_y = map_point(
                        (x, y),
                        from_space="canvas_norm",
                        to_space="source_norm",
                        canvas_size=(seq.width, seq.height),
                        source_size=source_size,
                        crop=settings["crop"],
                        rotation=settings["rotation"],
                        scale=settings["scale"],
                        fit=settings["fit"],
                        position=(settings["x"], settings["y"]),
                    )
                except ValueError:
                    continue
                left, top, right, bottom = settings["crop"]
                eps = 1e-9
                if (
                    left - eps <= source_x <= right + eps
                    and top - eps <= source_y <= bottom + eps
                ):
                    return track, clip
        return None


    def selection(
        self,
        frame=None,
        *,
        sequence: str | None = None,
        track: str | None = None,
        x=None,
        y=None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        name, seq = self._sequence_or_404(project, sequence)
        if seq.duration_frames <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {name} has no timeline frames",
                details={"sequence": name},
            )
        if frame is None:
            frame = 0
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise LiveError(400, "invalid_frame", "frame must be an integer")
        if frame < 0 or frame >= seq.duration_frames:
            raise LiveError(
                400,
                "frame_out_of_range",
                f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                details={"duration_frames": seq.duration_frames},
            )
        hit_point = None
        if x is not None or y is not None:
            if x is None or y is None:
                raise LiveError(
                    400,
                    "invalid_coordinates",
                    "Provide both x and y canvas-normalized coordinates",
                )
            try:
                x_value = _finite(x, "x")
                y_value = _finite(y, "y")
            except ValueError as exc:
                raise LiveError(400, "invalid_coordinates", str(exc)) from exc
            if not (0 <= x_value <= 1 and 0 <= y_value <= 1):
                raise LiveError(
                    400,
                    "invalid_coordinates",
                    "x and y must lie inside normalized canvas bounds [0, 1]",
                )
            hit_point = {"x": x_value, "y": y_value}
        if track is not None and not isinstance(track, str):
            raise LiveError(400, "invalid_request", "track must be a string")
        selected = None
        selected_track = None
        if track is not None:
            selected_track = next(
                (item for item in seq.tracks if item.id == track), None
            )
            if selected_track is None:
                raise LiveError(
                    404,
                    "unknown_track",
                    f"Unknown track: {track}",
                    details={"track": track},
                )
            clip = self._active_clip(seq, selected_track, frame)
            if clip is not None:
                selected = (selected_track, clip)
        elif hit_point is not None:
            selected = self._hit_clip(
                project, seq, frame, hit_point["x"], hit_point["y"]
            )
        else:
            selected = self._topmost_active(seq, frame, "video")
            if selected is None:
                selected = self._topmost_active(seq, frame, "audio")
        layers = []
        for z, candidate_track in enumerate(seq.tracks):
            if candidate_track.muted:
                continue
            for clip in candidate_track.clips:
                if (
                    clip.enabled
                    and clip.span.start <= frame < clip.span.end
                ):
                    layers.append(
                        {
                            "track": candidate_track.id,
                            "kind": candidate_track.kind,
                            "z": z,
                            "clip": self._clip_summary(
                                project, seq, candidate_track, clip
                            ),
                        }
                    )
        clip_doc = None
        track_doc = None
        object_doc = None
        span = None
        source_time = None
        if selected is not None:
            sel_track, sel_clip = selected
            clip_doc = self._clip_summary(project, seq, sel_track, sel_clip)
            track_doc = {
                "id": sel_track.id,
                "kind": sel_track.kind,
                "label": sel_track.id,
                "locked": sel_track.locked,
                "muted": sel_track.muted,
            }
            object_doc = {
                "kind": "clip",
                "id": sel_clip.id,
                "track": sel_track.id,
                "label": sel_clip.id,
            }
            span = _json_range(sel_clip.span)
            if sel_clip.span.start <= frame <= sel_clip.span.end:
                try:
                    seconds = sel_clip.map_time(frame, seq.fps)
                    source_time = {
                        "rational": str(seconds),
                        "seconds": float(seconds),
                    }
                except ValueError:
                    source_time = None
        return {
            "format": DESK_SELECTION_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name,
            "frame": frame,
            "timecode": seq.timecode(frame),
            "time_seconds": float(frame / seq.fps),
            "hit": hit_point,
            "object": object_doc,
            "clip": clip_doc,
            "track": track_doc,
            "span": span,
            "source_time": source_time,
            "layers": layers,
            "cues": [
                cue.model_dump(mode="json")
                for cue in seq.cues
                if cue.span.start <= frame < cue.span.end
            ],
            "markers": [
                marker.model_dump(mode="json")
                for marker in seq.markers
                if marker.at == frame
            ],
            "protected": [
                item.model_dump(mode="json")
                for item in seq.protected
                if item.span.start <= frame < item.span.end
            ],
        }

