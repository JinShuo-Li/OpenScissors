"""Typed parameters for captions.terminology."""

from string import Formatter
from typing import Literal

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    style_name: str = Field(
        default="TerminologyCallout",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Generated top-positioned definition callout style name.",
    )
    emphasis_style: str = Field(
        default="TermEmphasis",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Generated inline emphasis style name for matched terms in cues.",
    )
    cue_prefix: str = Field(
        default="term",
        pattern="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$",
        description="Prefix used for deterministic callout cue IDs.",
    )
    callout_template: str = Field(
        default="{term}: {definition}",
        min_length=1,
        description="Callout text template supporting {term} and {definition} fields.",
    )
    glossary: dict[str, str] = Field(
        default_factory=dict,
        description="Glossary terms mapped to short definitions.",
    )
    source: Literal["auto", "cues", "observations"] = Field(
        default="auto",
        description="Match existing caption cues or word/speech observations.",
    )
    max_callouts: int = Field(
        default=3,
        ge=1,
        le=1000,
        description="Maximum number of definition callout cues to generate.",
    )
    repeat_terms: bool = Field(
        default=False,
        description="Allow repeated callouts for later occurrences of the same term.",
    )
    emphasize: bool = Field(
        default=True,
        description="Add inline emphasis ranges to matched existing caption cues.",
    )
    case_sensitive: bool = Field(
        default=False,
        description="Match glossary terms with case sensitivity.",
    )
    whole_words: bool = Field(
        default=True,
        description="Require term matches not to touch adjacent word characters.",
    )
    max_gap_ms: int = Field(
        default=700,
        ge=0,
        le=10000,
        description="Group observation words into phrases across pauses up to this gap.",
    )
    max_duration_ms: int = Field(
        default=4000,
        ge=200,
        le=60000,
        description="Maximum observation phrase duration before splitting.",
    )
    max_words: int = Field(
        default=12,
        ge=1,
        le=100,
        description="Maximum observation words per phrase before splitting.",
    )
    split_on_punctuation: bool = Field(
        default=True,
        description="Split observation phrases after sentence-ending punctuation.",
    )
    split_speakers: bool = Field(
        default=True,
        description="Split observation phrases when observation speakers change.",
    )

    @model_validator(mode="after")
    def check_glossary(self) -> "Params":
        if self.style_name == self.emphasis_style:
            raise ValueError("Callout and emphasis caption styles must differ")
        for term, definition in self.glossary.items():
            if not term.strip():
                raise ValueError("Glossary terms must not be blank")
            if not definition.strip():
                raise ValueError("Glossary definitions must not be blank")
        try:
            parsed = list(Formatter().parse(self.callout_template))
        except ValueError as exc:
            raise ValueError(f"Invalid callout_template: {exc}") from exc
        for _literal, field, _spec, _conversion in parsed:
            if field is not None and field not in ("term", "definition"):
                raise ValueError(
                    "callout_template only supports {term} and {definition} fields"
                )
        try:
            rendered = self.callout_template.format(term="Term", definition="Definition")
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"Invalid callout_template: {exc}") from exc
        if not rendered.strip():
            raise ValueError("callout_template must produce non-empty callout text")
        return self
