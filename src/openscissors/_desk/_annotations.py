"""Annotation parsing, coordinate resolution, and persistence for DeskSession."""

from __future__ import annotations

from uuid import uuid4

from ..live import (
    LiveError,
    _copy,
)
from ._constants import (
    DESK_ANNOTATION_FORMAT,
    DESK_ANNOTATIONS_FORMAT,
    DESK_PROTOCOL,
    IDENTIFIER,
    MAX_ANNOTATIONS,
)
from ._geometry import (
    _crop_tuple,
    _finite,
    _normalized_rect,
    _positive_int,
    _rect_values,
    map_geometry,
    normalized_to_pixel,
    pixel_to_normalized,
)
from ._persistence import (
    _find_clip_in_sequence,
    _parse_client_id,
    _parse_comment,
    _require_mapping,
    _unknown_fields,
    compact_reference,
)


class _DeskAnnotationsMixin:
    def _parse_annotation_span(self, seq, body: dict) -> tuple[int, dict]:
        duration = seq.duration_frames
        if duration <= 0:
            raise LiveError(
                409,
                "empty_sequence",
                f"Sequence {seq.id} has no timeline frames",
                details={"sequence": seq.id},
            )
        raw_span = body.get("span")
        raw_frame = body.get("frame")
        if raw_span is None and raw_frame is None:
            raise LiveError(
                400, "invalid_span", "Provide an annotation frame or span"
            )
        span = None
        if raw_span is not None:
            if not isinstance(raw_span, dict):
                raise LiveError(
                    400, "invalid_span", "span must be an object with start and end"
                )
            unknown = sorted(set(raw_span) - {"start", "end"})
            if unknown:
                raise LiveError(
                    400,
                    "invalid_span",
                    "Unknown span field(s): " + ", ".join(unknown),
                )
            start = raw_span.get("start")
            end = raw_span.get("end")
            for label, value in (("start", start), ("end", end)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LiveError(
                        400, "invalid_span", f"span.{label} must be an integer frame"
                    )
            if start < 0 or end <= start:
                raise LiveError(
                    400,
                    "invalid_span",
                    "span must satisfy 0 <= start < end",
                )
            if end > duration:
                raise LiveError(
                    400,
                    "invalid_span",
                    f"span.end {end} exceeds sequence duration {duration}",
                    details={"duration_frames": duration},
                )
            span = {"start": start, "end": end, "length": end - start}
            frame = start
        else:
            frame = raw_frame
        if raw_frame is not None:
            if isinstance(raw_frame, bool) or not isinstance(raw_frame, int):
                raise LiveError(
                    400, "invalid_frame", "frame must be an integer"
                )
            if raw_frame < 0 or raw_frame >= duration:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {raw_frame} is outside sequence duration {duration}",
                    details={"duration_frames": duration},
                )
            if span is None:
                span = {
                    "start": raw_frame,
                    "end": raw_frame + 1,
                    "length": 1,
                }
            elif not span["start"] <= raw_frame < span["end"]:
                raise LiveError(
                    400,
                    "invalid_span",
                    "frame must lie inside the annotation span",
                )
            frame = raw_frame
        return frame, span


    def _parse_annotation_geometry(self, seq, raw) -> dict:
        if not isinstance(raw, dict):
            raise LiveError(
                400,
                "invalid_geometry",
                "geometry must be an object with normalized and/or pixel rects",
            )
        unknown = sorted(set(raw) - {"normalized", "pixel", "canvas", "proxy"})
        if unknown:
            raise LiveError(
                400,
                "invalid_geometry",
                "Unknown geometry field(s): " + ", ".join(unknown),
            )
        cw, ch = seq.width, seq.height
        try:
            canvas = raw.get("canvas")
            if canvas is not None:
                if not isinstance(canvas, dict) or set(canvas) != {"width", "height"}:
                    raise ValueError("canvas must contain width and height")
                canvas_w = _positive_int(canvas["width"], "canvas.width")
                canvas_h = _positive_int(canvas["height"], "canvas.height")
                if (canvas_w, canvas_h) != (cw, ch):
                    raise ValueError(
                        f"canvas must match sequence size {cw}x{ch}"
                    )
            proxy = raw.get("proxy")
            proxy_size = None
            if proxy is not None:
                if not isinstance(proxy, dict) or set(proxy) != {"width", "height"}:
                    raise ValueError("proxy must contain width and height")
                proxy_size = (
                    _positive_int(proxy["width"], "proxy.width"),
                    _positive_int(proxy["height"], "proxy.height"),
                )
                if proxy_size[0] > 16384 or proxy_size[1] > 16384:
                    raise ValueError("proxy dimensions are too large")
            normalized_raw = raw.get("normalized")
            pixel_raw = raw.get("pixel")
            if normalized_raw is None and pixel_raw is None:
                raise ValueError("geometry requires normalized or pixel")
            normalized = None
            if normalized_raw is not None:
                normalized = _normalized_rect(
                    normalized_raw, "geometry.normalized"
                )
            if pixel_raw is not None:
                pixel = _rect_values(pixel_raw, "geometry.pixel")
                ref_w, ref_h = proxy_size if proxy_size else (cw, ch)
                from_pixel = pixel_to_normalized(pixel, ref_w, ref_h)
                if normalized is None:
                    normalized = from_pixel
                else:
                    expected = normalized_to_pixel(normalized, ref_w, ref_h)
                    tolerance = max(0.05, max(ref_w, ref_h) * 1e-5)
                    for field in ("x", "y", "width", "height"):
                        if abs(expected[field] - pixel[field]) > tolerance:
                            raise ValueError(
                                f"geometry.normalized and geometry.pixel "
                                f"disagree on {field}"
                            )
            if normalized is None:
                raise ValueError("geometry requires normalized or pixel")
            geometry = {
                "normalized": normalized,
                "pixel": normalized_to_pixel(normalized, cw, ch),
                "canvas": {"width": cw, "height": ch},
            }
            if proxy_size is not None:
                geometry["proxy"] = {
                    "width": proxy_size[0],
                    "height": proxy_size[1],
                    "pixel": normalized_to_pixel(
                        normalized, proxy_size[0], proxy_size[1]
                    ),
                }
            return geometry
        except ValueError as exc:
            raise LiveError(400, "invalid_geometry", str(exc)) from exc


    def _parse_annotation_transform(self, raw) -> dict | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise LiveError(
                400, "invalid_geometry", "transform must be a JSON object"
            )
        unknown = sorted(
            set(raw) - {"crop", "rotation", "scale", "fit", "x", "y", "reframe"}
        )
        if unknown:
            raise LiveError(
                400,
                "invalid_geometry",
                "Unknown transform field(s): " + ", ".join(unknown),
            )
        try:
            crop = _crop_tuple(raw.get("crop", (0, 0, 1, 1)))
            rotation = _finite(raw.get("rotation", 0.0), "rotation")
            scale = _finite(raw.get("scale", 1.0), "scale")
            if scale <= 0:
                raise ValueError("scale must be positive")
            fit = raw.get("fit", "contain")
            if fit not in ("contain", "cover", "stretch"):
                raise ValueError("fit must be contain, cover or stretch")
            x = _finite(raw.get("x", 0.5), "x")
            y = _finite(raw.get("y", 0.5), "y")
            reframe_raw = raw.get("reframe")
            reframe = None
            if reframe_raw is not None:
                reframe = _normalized_rect(reframe_raw, "reframe")
                if (
                    crop != (0.0, 0.0, 1.0, 1.0)
                    or rotation != 0.0
                    or scale != 1.0
                    or fit != "contain"
                    or x != 0.5
                    or y != 0.5
                ):
                    raise ValueError(
                        "reframe cannot be combined with crop, rotation, "
                        "scale, fit, x or y"
                    )
        except ValueError as exc:
            raise LiveError(400, "invalid_geometry", str(exc)) from exc
        return {
            "crop": [crop[0], crop[1], crop[2], crop[3]],
            "rotation": rotation,
            "scale": scale,
            "fit": fit,
            "x": x,
            "y": y,
            "reframe": reframe,
        }


    def _resolve_annotation_object(self, project, seq, body: dict, frame: int):
        raw = body.get("object")
        label = body.get("label")

        def clean_label(value):
            if value is None:
                return None
            if not isinstance(value, str) or len(value) > 200:
                raise LiveError(
                    400,
                    "invalid_object",
                    "label must be a string of at most 200 characters",
                )
            stripped = value.strip()
            return stripped or None

        label = clean_label(label)
        if raw is None or raw == "canvas":
            pair = self._topmost_active(seq, frame, "video")
            if raw == "canvas" or pair is None:
                return (
                    {
                        "kind": "canvas",
                        "id": None,
                        "track": None,
                        "label": label or "canvas",
                    },
                    pair,
                )
            track, clip = pair
            return (
                {
                    "kind": "clip",
                    "id": clip.id,
                    "track": track.id,
                    "label": label or clip.id,
                },
                pair,
            )
        if isinstance(raw, str):
            raw = {"kind": "clip", "id": raw}
        if not isinstance(raw, dict):
            raise LiveError(
                400, "invalid_object", "object must be clip, track, canvas or an id"
            )
        unknown = sorted(set(raw) - {"kind", "id", "track", "label"})
        if unknown:
            raise LiveError(
                400,
                "invalid_object",
                "Unknown object field(s): " + ", ".join(unknown),
            )
        kind = raw.get("kind")
        object_label = label if label is not None else clean_label(raw.get("label"))
        if kind == "canvas":
            if raw.get("id") not in (None, ""):
                raise LiveError(
                    400, "invalid_object", "A canvas object cannot have an id"
                )
            pair = self._topmost_active(seq, frame, "video")
            return (
                {
                    "kind": "canvas",
                    "id": None,
                    "track": None,
                    "label": object_label or "canvas",
                },
                pair,
            )
        if kind not in ("clip", "track"):
            raise LiveError(
                400, "invalid_object", "object.kind must be clip, track or canvas"
            )
        ident = raw.get("id")
        if not isinstance(ident, str) or not ident or len(ident) > 128:
            raise LiveError(
                400, "invalid_object", "object.id must be a non-empty string"
            )
        if kind == "track":
            if raw.get("track") not in (None, ident):
                raise LiveError(
                    400, "invalid_object", "track object id and track must match"
                )
            track = next((item for item in seq.tracks if item.id == ident), None)
            if track is None:
                raise LiveError(
                    404, "unknown_track", f"Unknown track: {ident}"
                )
            clip = self._active_clip(seq, track, frame)
            pair = (track, clip) if clip is not None else None
            return (
                {
                    "kind": "track",
                    "id": track.id,
                    "track": track.id,
                    "label": object_label or track.id,
                },
                pair,
            )
        track_id = raw.get("track")
        if track_id is not None and not isinstance(track_id, str):
            raise LiveError(400, "invalid_object", "object.track must be a string")
        pair = _find_clip_in_sequence(seq, track_id, ident)
        if pair is None:
            raise LiveError(404, "unknown_clip", f"Unknown clip: {ident}")
        track, clip = pair
        return (
            {
                "kind": "clip",
                "id": clip.id,
                "track": track.id,
                "label": object_label or clip.id,
            },
            pair,
        )


    def _transform_doc(self, settings: dict) -> dict:
        return {
            "crop": [float(value) for value in settings["crop"]],
            "rotation": float(settings["rotation"]),
            "scale": float(settings["scale"]),
            "fit": settings["fit"],
            "x": float(settings["x"]),
            "y": float(settings["y"]),
            "reframe": _copy(settings.get("reframe")),
        }


    def _annotation_source(
        self,
        project,
        seq,
        frame: int,
        normalized_rect: dict,
        pair,
        override: dict | None,
    ):
        source_time = None
        source = None
        used_transform = None
        if pair is None:
            return source, source_time, used_transform
        track, clip = pair
        if clip.span.start <= frame <= clip.span.end:
            try:
                seconds = clip.map_time(frame, seq.fps)
                source_time = {
                    "rational": str(seconds),
                    "seconds": float(seconds),
                }
            except ValueError:
                source_time = None
        if track.kind != "video":
            return source, source_time, used_transform
        info = self._clip_source_info(project, seq, clip)
        if info is None:
            return source, source_time, used_transform
        if override is not None:
            settings = {
                "crop": tuple(override["crop"]),
                "rotation": override["rotation"],
                "scale": override["scale"],
                "fit": override["fit"],
                "x": override["x"],
                "y": override["y"],
                "reframe": override.get("reframe"),
            }
        else:
            settings = self._picture_settings_at(clip, frame)
        try:
            mapped = map_geometry(
                normalized_rect,
                from_space="canvas_norm",
                to_space="source_norm",
                canvas_size=(seq.width, seq.height),
                source_size=(info["width"], info["height"]),
                crop=settings["crop"],
                rotation=settings["rotation"],
                scale=settings["scale"],
                fit=settings["fit"],
                position=(settings["x"], settings["y"]),
                reframe=settings.get("reframe"),
            )
        except ValueError as exc:
            raise LiveError(
                400,
                "invalid_geometry",
                f"Could not map annotation to source coordinates: {exc}",
            ) from exc
        rect = mapped["rect"]
        source_w, source_h = info["width"], info["height"]
        eps = 1e-6
        within = (
            rect["x"] >= -eps
            and rect["y"] >= -eps
            and rect["x"] + rect["width"] <= 1 + eps
            and rect["y"] + rect["height"] <= 1 + eps
        )
        source = {
            "space": "source_norm",
            "normalized": rect,
            "pixel": {
                "x": rect["x"] * source_w,
                "y": rect["y"] * source_h,
                "width": rect["width"] * source_w,
                "height": rect["height"] * source_h,
            },
            "width": source_w,
            "height": source_h,
            "asset": clip.asset,
            "clip_id": clip.id,
            "track": track.id,
            "within_source": bool(within),
        }
        used_transform = self._transform_doc(settings)
        return source, source_time, used_transform


    def _annotation_public(self, record: dict) -> dict:
        public = _copy(record)
        public["reference"] = compact_reference(record)
        return public


    def _publish_annotation(self, action: str, record: dict) -> None:
        self.hub.publish(
            "annotation",
            revision=self.revision,
            action=action,
            annotation_id=record["id"],
            shared=True,
            annotation=self._annotation_public(record),
            reference=compact_reference(record),
        )


    def create_annotation(self, body: dict) -> dict:
        body = _require_mapping(body, "request")
        _unknown_fields(
            body,
            {
                "comment",
                "text",
                "frame",
                "span",
                "geometry",
                "object",
                "label",
                "shared",
                "client_id",
                "sequence",
                "transform",
                "expected_revision",
            },
            "annotation",
        )
        with self._annotation_lock:
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                        },
                    )
            if "comment" not in body and "text" not in body:
                raise LiveError(
                    400, "invalid_annotation", "An annotation requires a comment"
                )
            if (
                "comment" in body
                and "text" in body
                and body["comment"] != body["text"]
            ):
                raise LiveError(
                    400,
                    "invalid_annotation",
                    "Provide comment or text, not conflicting values",
                )
            comment = _parse_comment(body.get("comment", body.get("text")))
            shared = body.get("shared", False)
            if not isinstance(shared, bool):
                raise LiveError(
                    400, "invalid_annotation", "shared must be a boolean"
                )
            client_id = _parse_client_id(body.get("client_id"))
            name, seq = self._sequence_or_404(project, body.get("sequence"))
            frame, span = self._parse_annotation_span(seq, body)
            geometry = self._parse_annotation_geometry(seq, body.get("geometry"))
            object_doc, pair = self._resolve_annotation_object(
                project, seq, body, frame
            )
            override = self._parse_annotation_transform(body.get("transform"))
            source, source_time, used_transform = self._annotation_source(
                project,
                seq,
                frame,
                geometry["normalized"],
                pair,
                override,
            )
            records = self._read_annotations_file()
            if len(records) >= MAX_ANNOTATIONS:
                raise LiveError(
                    409,
                    "limit_exceeded",
                    f"Annotation store is limited to {MAX_ANNOTATIONS} records",
                )
            existing_ids = {item.get("id") for item in records}
            annotation_id = f"ann-{uuid4().hex[:12]}"
            while annotation_id in existing_ids:
                annotation_id = f"ann-{uuid4().hex[:12]}"
            record = {
                "format": DESK_ANNOTATION_FORMAT,
                "id": annotation_id,
                "sequence": name,
                "frame": frame,
                "span": span,
                "timecode": seq.timecode(frame),
                "revision": revision,
                "digest": digest,
                "created_revision": revision,
                "updated_revision": revision,
                "comment": comment,
                "object": object_doc,
                "geometry": geometry,
                "transform": used_transform,
                "transform_override": override,
                "source": source,
                "source_time": source_time,
                "shared": shared,
                "client_id": client_id,
            }
            records.append(record)
            self._write_annotations_file(records)
        if record["shared"]:
            self._publish_annotation("created", record)
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


    def update_annotation(self, annotation_id: str, body: dict) -> dict:
        body = _require_mapping(body, "request")
        if not isinstance(annotation_id, str) or not IDENTIFIER.fullmatch(
            annotation_id
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        action = body.get("action", "update")
        if action not in ("update", "delete"):
            raise LiveError(
                400, "invalid_request", "action must be update or delete"
            )
        if action == "delete":
            _unknown_fields(body, {"action", "client_id"}, "annotation")
            if "client_id" in body:
                _parse_client_id(body["client_id"])
            with self._annotation_lock:
                records = self._read_annotations_file()
                index = next(
                    (
                        position
                        for position, item in enumerate(records)
                        if item.get("id") == annotation_id
                    ),
                    None,
                )
                if index is None:
                    raise LiveError(
                        404,
                        "annotation_not_found",
                        f"Unknown annotation: {annotation_id}",
                    )
                removed = records.pop(index)
                self._write_annotations_file(records)
                self.refresh()
                _, revision, digest = self._snapshot()
            if removed.get("shared"):
                self.hub.publish(
                    "annotation",
                    revision=revision,
                    action="deleted",
                    annotation_id=annotation_id,
                    shared=True,
                )
            return {
                "ok": True,
                "deleted": annotation_id,
                "annotation_id": annotation_id,
                "revision": revision,
                "digest": digest,
                "event_seq": self.hub.last_seq,
            }
        _unknown_fields(
            body,
            {
                "action",
                "comment",
                "text",
                "frame",
                "span",
                "geometry",
                "object",
                "label",
                "shared",
                "client_id",
                "sequence",
                "transform",
                "expected_revision",
            },
            "annotation",
        )
        with self._annotation_lock:
            records = self._read_annotations_file()
            index = next(
                (
                    position
                    for position, item in enumerate(records)
                    if item.get("id") == annotation_id
                ),
                None,
            )
            if index is None:
                raise LiveError(
                    404,
                    "annotation_not_found",
                    f"Unknown annotation: {annotation_id}",
                )
            existing = records[index]
            old_shared = bool(existing.get("shared"))
            self.refresh()
            project, revision, digest = self._snapshot()
            expected = body.get("expected_revision")
            if expected is not None:
                if isinstance(expected, bool) or not isinstance(expected, int):
                    raise LiveError(
                        400,
                        "invalid_request",
                        "expected_revision must be an integer",
                    )
                if expected != revision:
                    raise LiveError(
                        409,
                        "revision_conflict",
                        f"Expected revision {expected}, current revision is {revision}",
                        details={
                            "expected_revision": expected,
                            "current_revision": revision,
                        },
                    )
            if (
                "sequence" in body
                and body["sequence"] != existing["sequence"]
            ):
                raise LiveError(
                    400,
                    "invalid_request",
                    "Annotation sequence cannot be changed",
                )
            name = existing["sequence"]
            seq = self._require_sequence(project, name)
            comment = existing["comment"]
            if "comment" in body or "text" in body:
                if (
                    "comment" in body
                    and "text" in body
                    and body["comment"] != body["text"]
                ):
                    raise LiveError(
                        400,
                        "invalid_annotation",
                        "Provide comment or text, not conflicting values",
                    )
                comment = _parse_comment(body.get("comment", body.get("text")))
            shared = existing["shared"]
            if "shared" in body:
                if not isinstance(body["shared"], bool):
                    raise LiveError(
                        400, "invalid_annotation", "shared must be a boolean"
                    )
                shared = body["shared"]
            client_id = existing.get("client_id")
            if "client_id" in body:
                client_id = _parse_client_id(body["client_id"])
            frame = existing["frame"]
            span = _copy(existing["span"])
            if "span" in body or "frame" in body:
                if "span" in body and "frame" not in body:
                    updated_frame, updated_span = self._parse_annotation_span(
                        seq, {"span": body["span"]}
                    )
                    if not (
                        updated_span["start"] <= existing["frame"] < updated_span["end"]
                    ):
                        updated_frame = updated_span["start"]
                    frame, span = updated_frame, updated_span
                else:
                    merged = {}
                    if "span" in body:
                        merged["span"] = body["span"]
                    if "frame" in body:
                        merged["frame"] = body["frame"]
                    if "span" not in body:
                        merged["span"] = {
                            "start": existing["span"]["start"],
                            "end": existing["span"]["end"],
                        }
                    frame, span = self._parse_annotation_span(seq, merged)
            geometry = existing["geometry"]
            if "geometry" in body:
                geometry = self._parse_annotation_geometry(
                    seq, body["geometry"]
                )
            override = existing.get("transform_override")
            if "transform" in body:
                override = self._parse_annotation_transform(body["transform"])
            if "object" in body or "label" in body:
                obj_body = {}
                if "object" in body:
                    obj_body["object"] = body["object"]
                else:
                    current = existing["object"]
                    if current["kind"] == "canvas":
                        obj_body["object"] = "canvas"
                    else:
                        obj_body["object"] = {
                            "kind": current["kind"],
                            "id": current.get("id"),
                            "track": current.get("track"),
                        }
                if "label" in body:
                    obj_body["label"] = body["label"]
                object_doc, pair = self._resolve_annotation_object(
                    project, seq, obj_body, frame
                )
            else:
                current = existing["object"]
                obj_ref = {
                    "kind": current["kind"],
                    "id": current.get("id"),
                    "track": current.get("track"),
                    "label": current.get("label"),
                }
                object_doc, pair = self._resolve_annotation_object(
                    project, seq, {"object": obj_ref}, frame
                )
            source, source_time, used_transform = self._annotation_source(
                project,
                seq,
                frame,
                geometry["normalized"],
                pair,
                override,
            )
            record = {
                **existing,
                "frame": frame,
                "span": span,
                "timecode": seq.timecode(frame),
                "revision": revision,
                "digest": digest,
                "updated_revision": revision,
                "comment": comment,
                "object": object_doc,
                "geometry": geometry,
                "transform": used_transform,
                "transform_override": override,
                "source": source,
                "source_time": source_time,
                "shared": shared,
                "client_id": client_id,
            }
            records[index] = record
            self._write_annotations_file(records)
        if record["shared"]:
            self._publish_annotation("updated", record)
        elif old_shared:
            self.hub.publish(
                "annotation",
                revision=revision,
                action="unshared",
                annotation_id=annotation_id,
                shared=False,
            )
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }


    def list_annotations(
        self,
        *,
        sequence: str | None = None,
        frame: int | None = None,
        scope: str = "all",
        client_id: str | None = None,
    ) -> dict:
        if scope not in ("all", "local", "shared"):
            raise LiveError(
                400, "invalid_query", "scope must be all, local or shared"
            )
        if frame is not None and (
            isinstance(frame, bool) or not isinstance(frame, int) or frame < 0
        ):
            raise LiveError(
                400, "invalid_frame", "frame must be a non-negative integer"
            )
        client_value = _parse_client_id(client_id)
        self.refresh()
        project, revision, digest = self._snapshot()
        name = None
        if sequence is not None:
            name, seq = self._sequence_or_404(project, sequence)
            if frame is not None and frame >= seq.duration_frames:
                raise LiveError(
                    400,
                    "frame_out_of_range",
                    f"Frame {frame} is outside sequence duration "
                    f"{seq.duration_frames}",
                    details={"duration_frames": seq.duration_frames},
                )
        with self._annotation_lock:
            records = self._read_annotations_file()
        selected = []
        for item in records:
            if name is not None and item.get("sequence") != name:
                continue
            if scope == "local" and item.get("shared"):
                continue
            if scope == "shared" and not item.get("shared"):
                continue
            if client_value is not None and not item.get("shared"):
                if item.get("client_id") != client_value:
                    continue
            if frame is not None:
                span = item.get("span") or {}
                if not span.get("start", 0) <= frame < span.get("end", 0):
                    continue
            selected.append(self._annotation_public(item))
        return {
            "format": DESK_ANNOTATIONS_FORMAT,
            "protocol": DESK_PROTOCOL,
            "revision": revision,
            "digest": digest,
            "sequence": name or self.sequence,
            "count": len(selected),
            "annotations": selected,
            "event_seq": self.hub.last_seq,
        }


    def get_annotation(
        self, annotation_id: str, *, client_id: str | None = None
    ) -> dict:
        if not isinstance(annotation_id, str) or not IDENTIFIER.fullmatch(
            annotation_id
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        client_value = _parse_client_id(client_id)
        self.refresh()
        _, revision, digest = self._snapshot()
        with self._annotation_lock:
            records = self._read_annotations_file()
        record = next(
            (item for item in records if item.get("id") == annotation_id), None
        )
        if record is None:
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        if (
            client_value is not None
            and not record.get("shared")
            and record.get("client_id") != client_value
        ):
            raise LiveError(
                404, "annotation_not_found", f"Unknown annotation: {annotation_id}"
            )
        return {
            "ok": True,
            "annotation": self._annotation_public(record),
            "revision": revision,
            "digest": digest,
            "event_seq": self.hub.last_seq,
        }

