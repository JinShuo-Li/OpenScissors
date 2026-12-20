"""Manifest, preview render, frame, and thumbnail operations for LiveSession."""

import hashlib
import io
import os
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import uuid4

from PIL import Image

from ..color_management import session_color_metadata
from ..media import render as render_media
from ..model import Project, Sequence
from ..plan import plan
from ..timing import FrameRange
from ..video import frames as video_frames
from ._protocol import (
    KEY_PATTERN,
    MANIFEST_FORMAT,
    PROTOCOL,
    LiveError,
    _copy,
    _json_range,
    _sequence_slug,
    _sha256_text,
)


class _LiveMediaMixin:
    def _media_url(
        self,
        sequence_name: str,
        window: FrameRange,
        key: str,
    ) -> str:
        query = urlencode(
            {
                "sequence": sequence_name,
                "start": window.start,
                "end": window.end,
                "key": key,
            }
        )
        return f"/api/media?{query}"


    def _preview_public(self, meta: dict | None, key: str) -> dict:
        if meta is None:
            return {
                "ready": False,
                "cache_key": key,
                "reused": False,
                "renderer": None,
            }
        public = {
            field: _copy(meta[field])
            for field in (
                "key",
                "sequence",
                "window",
                "start",
                "end",
                "revision",
                "digest",
                "file",
                "bytes",
                "width",
                "height",
                "reused",
                "renderer",
                "force",
            )
            if field in meta
        }
        public["ready"] = True
        public["cache_key"] = meta["key"]
        public["media_url"] = meta.get(
            "media_url",
            self._media_url(
                meta["sequence"],
                FrameRange(start=meta["start"], end=meta["end"]),
                meta["key"],
            ),
        )
        public["render_url"] = self._render_url()
        return public


    def _clock_info(self, sequence: Sequence, window: FrameRange) -> dict:
        return {
            "fps": float(sequence.fps),
            "frame_rate": str(sequence.fps),
            "sample_rate": sequence.sample_rate,
            "duration_frames": sequence.duration_frames,
            "frame_duration_seconds": float(1 / sequence.fps),
            "start_seconds": float(window.start / sequence.fps),
            "end_seconds": float(window.end / sequence.fps),
            "start_timecode": sequence.timecode(window.start),
            "end_timecode": sequence.timecode(window.end - 1),
            "sample_at_start": sequence.sample_at(window.start),
            "sample_at_end": sequence.sample_at(window.end),
        }


    def manifest(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        sequence_name = sequence or self.sequence
        seq = self._require_sequence(project, sequence_name)
        range_obj = self._resolve_window(
            seq, sequence_name, start=start, end=end, window=window
        )
        preview_plan = plan(seq, range_obj)
        key = self._preview_key(digest, sequence_name, range_obj)
        with self._state_lock:
            meta = self._previews.get(key)
            if meta is not None and not Path(meta["path"]).is_file():
                meta = None
            preview = self._preview_public(meta, key)
            stats = _copy(self._stats)
            last_event_seq = self.hub.last_seq
        full_range = FrameRange(start=0, end=seq.duration_frames)
        request = self._range_request(sequence_name, range_obj)
        preview["render_request"] = request
        preview["render_url"] = self._render_url()
        preview["frames_url_template"] = (
            f"/api/frame/{{frame}}?sequence={quote(sequence_name)}"
        )
        preview["thumbnail_url_template"] = (
            f"/api/thumbnail/{{frame}}?sequence={quote(sequence_name)}&w={{width}}"
        )
        preview["media_url"] = self._media_url(sequence_name, range_obj, key)
        preview["url"] = preview["media_url"]
        encoded_seq = quote(sequence_name)
        manifest_query = urlencode(
            {"sequence": sequence_name, "start": range_obj.start, "end": range_obj.end}
        )
        try:
            color_metadata = session_color_metadata(
                project, self.root, sequence=sequence_name
            )
        except Exception as exc:  # pragma: no cover - defensive diagnostics path
            color_metadata = {
                "available": False,
                "automatic_transform": False,
                "error": str(exc),
            }
        tracks = []
        for track in seq.tracks:
            doc = track.model_dump(mode="json")
            doc.pop("_internal", None)
            tracks.append(doc)
        return {
            "format": MANIFEST_FORMAT,
            "protocol": PROTOCOL,
            "session_id": self.session_id,
            "revision": revision,
            "digest": digest,
            "sequence": sequence_name,
            "sequences": [item.id for item in project.sequences],
            "window": _json_range(range_obj),
            "plan": preview_plan.model_dump(mode="json"),
            "clock": self._clock_info(seq, range_obj),
            "playback": {
                "mode": "full" if range_obj == full_range else "range",
                "loop": True,
                "step": 1,
                "slider": True,
                "start_frame": range_obj.start,
                "end_frame": range_obj.end,
                "frame_count": range_obj.length,
                "frame_duration_seconds": float(1 / seq.fps),
                "fps": float(seq.fps),
                "manifest_url": f"/api/manifest?{manifest_query}",
                "frame_url_template": (
                    f"/api/frame/{{frame}}?sequence={encoded_seq}"
                ),
                "thumbnail_url_template": (
                    f"/api/thumbnail/{{frame}}?sequence={encoded_seq}&w={{width}}"
                ),
                "events_url": "/api/events",
                "controls": {
                    "step_forward": 1,
                    "step_back": 1,
                    "loop": True,
                    "scrub": True,
                },
            },
            "preview": preview,
            "tracks": tracks,
            "markers": [m.model_dump(mode="json") for m in seq.markers],
            "protected": [p.model_dump(mode="json") for p in seq.protected],
            "cache": {
                "stats": stats,
                "preview": {
                    "key": key,
                    "ready": preview["ready"],
                    "reused": preview["reused"],
                    "renderer": preview.get("renderer"),
                },
                "frames": stats["frame_cache"],
                "thumbnails": stats["thumbnail_cache"],
                "renderer": stats["renderer_cache"],
            },
            "managed_color": color_metadata,
            "collaboration": self._collaboration_summary(),
            "event_seq": last_event_seq,
            "loopback_only": True,
        }


    def render_preview(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        force: bool = False,
    ) -> dict:
        if not isinstance(force, bool):
            raise LiveError(400, "invalid_request", "force must be a boolean")
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            range_obj = self._resolve_window(
                seq, sequence_name, start=start, end=end, window=window
            )
            key = self._preview_key(digest, sequence_name, range_obj)
            with self._state_lock:
                existing = self._previews.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None and not force:
                    self._stats["preview_cache"]["hits"] += 1
                    existing["reused"] = True
                    existing["force"] = False
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    self._last_preview = {
                        "key": key,
                        "revision": revision,
                        "reused": True,
                    }
                else:
                    meta = None
            if meta is not None:
                self.hub.publish(
                    "render",
                    revision=revision,
                    sequence=sequence_name,
                    window=_json_range(range_obj),
                    cache_key=key,
                    digest=digest,
                    reused=True,
                    force=False,
                    media_url=meta.get("media_url"),
                    renderer=meta.get("renderer"),
                )
                public = self._preview_public(meta, key)
                public["render_request"] = self._range_request(
                    sequence_name, range_obj
                )
                return public
            with self._state_lock:
                self._stats["preview_cache"]["misses"] += 1
            previews_dir = self._artifact_path("previews")
            previews_dir.mkdir(parents=True, exist_ok=True)
            target = self._artifact_path("previews") / f"{key}.mp4"
            temp = target.with_name(f".{key}.{uuid4().hex}.tmp.mp4")
            render_stats = {"hits": 0, "misses": 0}
            total = range_obj.length
            self.hub.publish(
                "progress",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                phase="start",
                rendered=0,
                total=total,
            )

            def on_progress(payload):
                self.hub.publish(
                    "progress",
                    revision=revision,
                    sequence=sequence_name,
                    window=_json_range(range_obj),
                    cache_key=key,
                    digest=digest,
                    phase=payload.get("phase"),
                    rendered=payload.get("rendered"),
                    total=payload.get("total", total),
                )

            try:
                rendered_plan = render_media(
                    project,
                    sequence_name,
                    temp,
                    root=self.root,
                    window=range_obj,
                    preview=True,
                    stats=render_stats,
                    overwrite=True,
                    progress=on_progress,
                )
                os.replace(temp, target)
            except Exception:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            renderer_stats = {
                "hits": int(render_stats.get("hits", 0)),
                "misses": int(render_stats.get("misses", 0)),
            }
            media_url = self._media_url(sequence_name, range_obj, key)
            meta = {
                "key": key,
                "sequence": sequence_name,
                "window": _json_range(range_obj),
                "start": range_obj.start,
                "end": range_obj.end,
                "revision": revision,
                "digest": digest,
                "path": str(target),
                "file": f"previews/{target.name}",
                "bytes": target.stat().st_size,
                "width": rendered_plan.width,
                "height": rendered_plan.height,
                "reused": False,
                "force": force,
                "renderer": renderer_stats,
                "media_url": media_url,
            }
            with self._state_lock:
                self._previews[key] = meta
                self._stats["renderer_cache"]["hits"] += renderer_stats["hits"]
                self._stats["renderer_cache"]["misses"] += renderer_stats["misses"]
                self._last_preview = {
                    "key": key,
                    "revision": revision,
                    "reused": False,
                }
                meta_copy = _copy({k: v for k, v in meta.items() if k != "path"})
            self.hub.publish(
                "progress",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                phase="complete",
                rendered=total,
                total=total,
            )
            self.hub.publish(
                "render",
                revision=revision,
                sequence=sequence_name,
                window=_json_range(range_obj),
                cache_key=key,
                digest=digest,
                reused=False,
                force=force,
                media_url=media_url,
                bytes=meta_copy["bytes"],
                width=meta_copy["width"],
                height=meta_copy["height"],
                renderer=renderer_stats,
            )
            public = self._preview_public(meta, key)
            public["render_request"] = self._range_request(sequence_name, range_obj)
            return public


    def media_lookup(
        self,
        start=None,
        end=None,
        *,
        sequence: str | None = None,
        window=None,
        key: str | None = None,
    ) -> dict:
        self.refresh()
        project, revision, digest = self._snapshot()
        sequence_name = sequence or self.sequence
        seq = self._require_sequence(project, sequence_name)
        if key is not None:
            if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
                raise LiveError(400, "invalid_cache_key", "Invalid preview cache key")
            with self._state_lock:
                meta = self._previews.get(key)
            if meta is None or not Path(meta["path"]).is_file():
                raise LiveError(
                    404,
                    "preview_not_found",
                    "Preview artifact is not cached for that key",
                    details={"cache_key": key},
                )
            if sequence is not None and sequence != meta["sequence"]:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Preview key belongs to another sequence",
                )
            return self._media_info(meta)
        range_obj = self._resolve_window(
            seq, sequence_name, start=start, end=end, window=window
        )
        current_key = self._preview_key(digest, sequence_name, range_obj)
        with self._state_lock:
            meta = self._previews.get(current_key)
            stale = any(
                item["sequence"] == sequence_name
                and item["start"] == range_obj.start
                and item["end"] == range_obj.end
                and item["digest"] != digest
                for item in self._previews.values()
            )
        if meta is None or not Path(meta["path"]).is_file():
            request = self._range_request(sequence_name, range_obj)
            raise LiveError(
                404,
                "render_required",
                "No preview is cached for the current revision and range",
                details={
                    "revision": revision,
                    "digest": digest,
                    "sequence": sequence_name,
                    "window": _json_range(range_obj),
                    "cache_key": current_key,
                    "stale": stale,
                    "render_url": self._render_url(),
                    "render_request": request,
                },
            )
        return self._media_info(meta)


    def _media_info(self, meta: dict) -> dict:
        path = Path(meta["path"])
        # Defense in depth: never serve a path outside the session directory.
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise LiveError(
                404, "preview_not_found", "Preview artifact is missing"
            ) from exc
        if not resolved.is_relative_to(self.session_dir.resolve()):
            raise LiveError(403, "path_escape", "Preview path escapes session root")
        size = resolved.stat().st_size
        return {
            "path": resolved,
            "bytes": size,
            "etag": meta["key"],
            "content_type": "video/mp4",
            "cache_key": meta["key"],
            "sequence": meta["sequence"],
            "window": _copy(meta["window"]),
            "revision": meta["revision"],
            "digest": meta["digest"],
            "width": meta.get("width"),
            "height": meta.get("height"),
            "reused": meta.get("reused", False),
            "renderer": _copy(meta.get("renderer")),
        }


    def frame_artifact(self, frame: int, *, sequence: str | None = None) -> dict:
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise LiveError(400, "invalid_frame", "frame must be an integer")
            if frame < 0 or frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
            key = _sha256_text(f"{digest}:{sequence_name}:{frame}")[:24]
            slug = _sequence_slug(sequence_name)
            with self._state_lock:
                existing = self._frames.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None:
                    self._stats["frame_cache"]["hits"] += 1
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    meta["reused"] = True
                else:
                    meta = None
            if meta is None:
                payload, renderer_stats = self._render_frame_payload(
                    project, seq, sequence_name, frame, revision, digest
                )
                frames_dir = self._artifact_path("frames")
                frames_dir.mkdir(parents=True, exist_ok=True)
                target = frames_dir / f"{digest[:16]}_{slug}_{frame}.png"
                temp = target.with_name(
                    f".{target.name}.{uuid4().hex}.tmp.png"
                )
                try:
                    target_payload = payload
                    temp.write_bytes(target_payload)
                    os.replace(temp, target)
                except Exception:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise
                etag = hashlib.sha256(payload).hexdigest()
                meta = {
                    "key": key,
                    "sequence": sequence_name,
                    "frame": frame,
                    "revision": revision,
                    "digest": digest,
                    "path": str(target),
                    "file": f"frames/{target.name}",
                    "bytes": len(payload),
                    "width": seq.width,
                    "height": seq.height,
                    "reused": False,
                    "renderer": renderer_stats,
                    "etag": etag,
                }
                with self._state_lock:
                    self._frames[key] = meta
                    self._stats["frame_cache"]["misses"] += 1
                    self._stats["renderer_cache"]["hits"] += renderer_stats["hits"]
                    self._stats["renderer_cache"]["misses"] += renderer_stats[
                        "misses"
                    ]
            data = Path(meta["path"]).read_bytes()
            etag = meta.get("etag") or hashlib.sha256(data).hexdigest()
            self.hub.publish(
                "frame",
                revision=meta["revision"],
                sequence=sequence_name,
                frame=frame,
                cache_key=key,
                digest=meta["digest"],
                reused=meta["reused"],
                etag=etag,
            )
            return {
                "data": data,
                "path": meta["path"],
                "content_type": "image/png",
                "etag": etag,
                "cache_key": key,
                "frame": frame,
                "sequence": sequence_name,
                "width": meta["width"],
                "height": meta["height"],
                "revision": meta["revision"],
                "digest": meta["digest"],
                "reused": meta["reused"],
                "renderer": _copy(meta.get("renderer")),
            }


    def _render_frame_payload(
        self,
        project: Project,
        seq: Sequence,
        sequence_name: str,
        frame: int,
        revision: int,
        digest: str,
    ):
        stats = {"hits": 0, "misses": 0}
        window = FrameRange(start=frame, end=frame + 1)
        iterator = video_frames(
            project, seq, window, self.root, preview=True, stats=stats
        )
        try:
            raw = next(iterator)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
        expected = seq.width * seq.height * 3
        if len(raw) != expected:
            raise LiveError(
                500,
                "frame_size_mismatch",
                f"Renderer returned {len(raw)} bytes, expected {expected}",
            )
        image = Image.frombytes("RGB", (seq.width, seq.height), raw)
        target = io.BytesIO()
        image.save(target, format="PNG")
        renderer_stats = {
            "hits": int(stats.get("hits", 0)),
            "misses": int(stats.get("misses", 0)),
        }
        return target.getvalue(), renderer_stats


    def frame_png(self, frame: int, *, sequence: str | None = None) -> bytes:
        return self.frame_artifact(frame, sequence=sequence)["data"]


    def thumbnail_artifact(
        self,
        frame: int,
        *,
        sequence: str | None = None,
        width: int = 320,
    ) -> dict:
        if isinstance(width, bool) or not isinstance(width, int):
            raise LiveError(400, "invalid_width", "width must be an integer")
        if width < 1 or width > 4096:
            raise LiveError(
                400,
                "invalid_width",
                "width must be between 1 and 4096 pixels",
            )
        with self._render_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            sequence_name = sequence or self.sequence
            seq = self._require_sequence(project, sequence_name)
            if isinstance(frame, bool) or not isinstance(frame, int):
                raise LiveError(400, "invalid_frame", "frame must be an integer")
            if frame < 0 or frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration {seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
            key = _sha256_text(
                f"{digest}:{sequence_name}:{frame}:{width}"
            )[:24]
            slug = _sequence_slug(sequence_name)
            with self._state_lock:
                existing = self._thumbnails.get(key)
                if existing is not None and not Path(existing["path"]).is_file():
                    existing = None
                if existing is not None:
                    self._stats["thumbnail_cache"]["hits"] += 1
                    meta = _copy(existing)
                    meta["path"] = existing["path"]
                    meta["reused"] = True
                else:
                    meta = None
            if meta is None:
                base = self.frame_artifact(frame, sequence=sequence_name)
                with Image.open(io.BytesIO(base["data"])) as image:
                    src_width, src_height = image.size
                    new_height = max(1, round(src_height * width / src_width))
                    resized = image.resize(
                        (width, new_height), Image.Resampling.LANCZOS
                    )
                    buffer = io.BytesIO()
                    resized.save(buffer, format="PNG")
                    payload = buffer.getvalue()
                thumbs_dir = self._artifact_path("thumbnails")
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                target = thumbs_dir / (
                    f"{digest[:16]}_{slug}_{frame}_{width}.png"
                )
                temp = target.with_name(
                    f".{target.name}.{uuid4().hex}.tmp.png"
                )
                try:
                    temp.write_bytes(payload)
                    os.replace(temp, target)
                except Exception:
                    try:
                        temp.unlink()
                    except OSError:
                        pass
                    raise
                etag = hashlib.sha256(payload).hexdigest()
                meta = {
                    "key": key,
                    "sequence": sequence_name,
                    "frame": frame,
                    "width": width,
                    "height": new_height,
                    "source_width": src_width,
                    "source_height": src_height,
                    "revision": revision,
                    "digest": digest,
                    "path": str(target),
                    "file": f"thumbnails/{target.name}",
                    "bytes": len(payload),
                    "reused": False,
                    "etag": etag,
                }
                with self._state_lock:
                    self._thumbnails[key] = meta
                    self._stats["thumbnail_cache"]["misses"] += 1
            data = Path(meta["path"]).read_bytes()
            etag = meta.get("etag") or hashlib.sha256(data).hexdigest()
            self.hub.publish(
                "thumbnail",
                revision=meta["revision"],
                sequence=sequence_name,
                frame=frame,
                width=width,
                cache_key=key,
                digest=meta["digest"],
                reused=meta["reused"],
                etag=etag,
            )
            return {
                "data": data,
                "path": meta["path"],
                "content_type": "image/png",
                "etag": etag,
                "cache_key": key,
                "frame": frame,
                "sequence": sequence_name,
                "width": meta["width"],
                "height": meta["height"],
                "source_width": meta.get("source_width"),
                "source_height": meta.get("source_height"),
                "revision": meta["revision"],
                "digest": meta["digest"],
                "reused": meta["reused"],
            }


    def thumbnail_png(
        self,
        frame: int,
        *,
        sequence: str | None = None,
        width: int = 320,
    ) -> bytes:
        return self.thumbnail_artifact(
            frame, sequence=sequence, width=width
        )["data"]

