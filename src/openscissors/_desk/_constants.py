"""Format identifiers, limits, regexes, and CSP constants for the review desk."""

from __future__ import annotations

import re
from pathlib import Path

DESK_PROTOCOL = "openscissors.desk/1"
DESK_STATE_FORMAT = "openscissors.desk.state/1"
DESK_TIMELINE_FORMAT = "openscissors.desk.timeline/1"
DESK_SELECTION_FORMAT = "openscissors.desk.selection/1"
DESK_WAVEFORM_FORMAT = "openscissors.desk.waveform/1"
DESK_FILMSTRIP_FORMAT = "openscissors.desk.filmstrip/1"
DESK_ANNOTATION_FORMAT = "openscissors.desk.annotation/1"
DESK_ANNOTATIONS_FORMAT = "openscissors.desk.annotations/1"
DESK_REFERENCE_FORMAT = "openscissors.desk.reference/1"
DESK_CANDIDATE_FORMAT = "openscissors.desk.candidate/1"
DESK_CANDIDATES_FORMAT = "openscissors.desk.candidates/1"
DESK_HANDOFF_FORMAT = "openscissors.desk.handoff/1"
DESK_HANDOFFS_FORMAT = "openscissors.desk.handoffs/1"
DESK_COORDINATES_FORMAT = "openscissors.desk.coordinates/1"
DESK_SCENES_FORMAT = "openscissors.desk.scenes/1"
DESK_CONTROLS_FORMAT = "openscissors.desk.controls/1"
DESK_CONTROLS_PATCH_FORMAT = "openscissors.desk.controls.patch/1"

DESK_CSP = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'"
)

MAX_ANNOTATIONS = 1000
MAX_CANDIDATES = 200
MAX_HANDOFFS = 500
MAX_COMMENT = 4000
SPACES = ("canvas_norm", "canvas_px", "source_norm", "source_px")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HANDOFF_ID = re.compile(r"^handoff-(\d+)$")
DESK_HTML_PATH = Path(__file__).resolve().parent.parent / "desk.html"


