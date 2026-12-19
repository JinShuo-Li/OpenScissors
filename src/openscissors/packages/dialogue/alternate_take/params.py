"""Typed parameters for dialogue.alternate_take."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    offset_ms: int = Field(
        default=0,
        ge=-600000,
        le=600000,
        description="Global source offset in milliseconds applied to every alternate take.",
        json_schema_extra={"unit": "ms"},
    )
    allow_missing_audio: bool = Field(
        default=False,
        description="Allow selecting an alternate asset without the target track stream.",
    )
