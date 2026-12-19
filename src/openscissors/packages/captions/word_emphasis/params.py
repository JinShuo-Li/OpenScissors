"""Typed parameters for captions.word_emphasis."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    style_name: str = Field(
        default="WordEmphasis",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Generated emphasis style name used for keyword runs.",
    )
    keywords: tuple[str, ...] = Field(
        default=(),
        description="Literal keywords to emphasize. Inputs may add more at request time.",
    )
    case_sensitive: bool = Field(
        default=False,
        description="Match keywords with case sensitivity.",
    )
    whole_words: bool = Field(
        default=True,
        description="Require keyword matches not to touch adjacent word characters.",
    )
    max_highlights: int = Field(
        default=0,
        ge=0,
        le=10000,
        description="Maximum highlights to add; zero means unlimited.",
    )

    @model_validator(mode="after")
    def check_keywords(self) -> "Params":
        for keyword in self.keywords:
            if not keyword.strip():
                raise ValueError("Keywords must not be empty or whitespace only")
        return self
