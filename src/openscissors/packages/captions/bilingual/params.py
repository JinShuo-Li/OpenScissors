"""Typed parameters for captions.bilingual."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    primary_style: str = Field(
        default="BilingualPrimary",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Caption style name emitted for the primary-language cue lines.",
    )
    secondary_style: str = Field(
        default="BilingualSecondary",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Caption style name emitted for translated cue lines.",
    )
    cue_prefix: str = Field(
        default="bilingual",
        pattern="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$",
        description="Prefix used for deterministic phrase cue IDs.",
    )
    max_gap_ms: int = Field(
        default=700,
        ge=0,
        le=10000,
        description="Split phrases across pauses longer than this threshold.",
    )
    max_duration_ms: int = Field(
        default=4000,
        ge=200,
        le=60000,
        description="Target maximum phrase duration before breaking at an allowed boundary.",
    )
    max_words: int = Field(
        default=12,
        ge=1,
        le=100,
        description="Target maximum words per phrase before breaking at an allowed boundary.",
    )
    split_on_punctuation: bool = Field(
        default=True,
        description="Split phrase groups after sentence-ending punctuation.",
    )
    split_speakers: bool = Field(
        default=True,
        description="Split phrases whenever the observation speaker changes.",
    )
    line_width_fraction: float = Field(
        default=0.86,
        gt=0.1,
        le=1.0,
        description="Available line width as a fraction of the sequence width.",
    )
    max_lines: int = Field(
        default=2,
        ge=1,
        le=6,
        description="Advisory maximum wrapped lines per language block.",
    )
    max_reading_cps: float = Field(
        default=17.0,
        gt=0.0,
        le=100.0,
        description="Advisory reading-speed ceiling in characters per second.",
    )

    @model_validator(mode="after")
    def check_names(self) -> "Params":
        if self.primary_style == self.secondary_style:
            raise ValueError("Primary and secondary caption styles must differ")
        return self
