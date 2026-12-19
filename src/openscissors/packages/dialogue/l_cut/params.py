"""Typed parameters for dialogue.l_cut."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=8,
        ge=1,
        le=240,
        description="Frames of outgoing audio tail after each matching video cut.",
        json_schema_extra={"unit": "frames"},
    )
    allow_shorter: bool = Field(
        default=True,
        description="Use a shorter audio tail when handles run out.",
    )
