"""Typed parameters for dialogue.j_cut."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=8,
        ge=1,
        le=240,
        description="Frames of audio lead before each matching video cut.",
        json_schema_extra={"unit": "frames"},
    )
    allow_shorter: bool = Field(
        default=True,
        description="Use a shorter audio lead when handles run out.",
    )
