"""Typed parameters for captions.speaker_labels."""

from string import Formatter
from typing import Literal

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    style_name: str = Field(
        default="SpeakerLabel",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Generated top-positioned label style name.",
    )
    cue_prefix: str = Field(
        default="speaker",
        pattern="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$",
        description="Prefix used for deterministic speaker label cue IDs.",
    )
    label_template: str = Field(
        default="{speaker}",
        min_length=1,
        description="Template for label text; only the {speaker} field is supported.",
    )
    labels: dict[str, str] = Field(
        default_factory=dict,
        description="Optional display label overrides keyed by cleaned speaker name.",
    )
    max_gap_ms: int = Field(
        default=750,
        ge=0,
        le=600000,
        description="Maximum pause between same-speaker units before starting a new turn.",
    )
    label_mode: Literal["turn", "lead"] = Field(
        default="turn",
        description="Show the label for the full turn or only for the turn's leading window.",
    )
    lead_ms: int = Field(
        default=1500,
        ge=50,
        le=600000,
        description="Leading label duration when label_mode is lead.",
    )
    source: Literal["auto", "cues", "observations"] = Field(
        default="auto",
        description="Speaker source; auto prefers labelled existing cues then observations.",
    )
    max_turns: int = Field(
        default=0,
        ge=0,
        le=100000,
        description="Maximum number of turns to label; zero means unlimited.",
    )

    @model_validator(mode="after")
    def check_template(self) -> "Params":
        try:
            parsed = list(Formatter().parse(self.label_template))
        except ValueError as exc:
            raise ValueError(f"Invalid label_template: {exc}") from exc
        for _literal, field, _spec, _conversion in parsed:
            if field is not None and field != "speaker":
                raise ValueError(
                    "label_template only supports the {speaker} replacement field"
                )
        for speaker, label in self.labels.items():
            if not speaker.strip():
                raise ValueError("Speaker label override keys must not be blank")
            if not label.strip():
                raise ValueError("Speaker label override values must not be blank")
        return self
