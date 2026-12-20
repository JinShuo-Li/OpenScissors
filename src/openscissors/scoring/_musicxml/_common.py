"""Shared constants, pitch mappings, and XML/rational helpers for MusicXML."""


import re
import xml.etree.ElementTree as ET
from fractions import Fraction

from ..._common import fresh_id as _fresh_id
from ..models import (
    KeySignature,
)

_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_NCNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")

_PC_STEP_SHARP = (
    ("C", 0), ("C", 1), ("D", 0), ("D", 1), ("E", 0), ("F", 0),
    ("F", 1), ("G", 0), ("G", 1), ("A", 0), ("A", 1), ("B", 0),
)
_PC_STEP_FLAT = (
    ("C", 0), ("D", -1), ("D", 0), ("E", -1), ("E", 0), ("F", 0),
    ("G", -1), ("G", 0), ("A", -1), ("A", 0), ("B", -1), ("B", 0),
)
_STEP_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_STEP_ORDER = ("C", "D", "E", "F", "G", "A", "B")

_QUALITY_TO_XML = {
    "maj": "major",
    "min": "minor",
    "dim": "diminished",
    "aug": "augmented",
    "dom7": "dominant",
    "maj7": "major-seventh",
    "min7": "minor-seventh",
    "dim7": "diminished-seventh",
    "halfdim7": "half-diminished",
    "sus2": "suspended-second",
    "sus4": "suspended-fourth",
    "minmaj7": "major-minor",
    "6": "major-sixth",
    "min6": "minor-sixth",
    "9": "dominant-ninth",
    "min9": "minor-ninth",
    "maj9": "major-ninth",
    "add9": "other",
    "5": "power",
}
_XML_TO_QUALITY = {
    "major": "maj",
    "minor": "min",
    "diminished": "dim",
    "augmented": "aug",
    "dominant": "dom7",
    "major-seventh": "maj7",
    "minor-seventh": "min7",
    "diminished-seventh": "dim7",
    "half-diminished": "halfdim7",
    "suspended-second": "sus2",
    "suspended-fourth": "sus4",
    "major-minor": "minmaj7",
    "major-sixth": "6",
    "minor-sixth": "min6",
    "dominant-ninth": "9",
    "minor-ninth": "min9",
    "major-ninth": "maj9",
    "power": "5",
}
_CLEF_TO_XML = {
    "treble": ("G", "2"),
    "bass": ("F", "4"),
    "alto": ("C", "3"),
    "tenor": ("C", "4"),
    "percussion": ("percussion", "2"),
    "grand": ("G", "2"),
}
_XML_TO_CLEF = {
    ("G", "2"): "treble",
    ("F", "4"): "bass",
    ("C", "3"): "alto",
    ("C", "4"): "tenor",
    ("percussion", "2"): "percussion",
    ("percussion", "1"): "percussion",
    ("G", "1"): "grand",
}
_ARTICULATION_TO_XML = {
    "staccato": "staccato",
    "accent": "accent",
    "tenuto": "tenuto",
    "marcato": "strong-accent",
    "staccatissimo": "staccatissimo",
    "spiccato": "spiccato",
}
_XML_TO_ARTICULATION = {
    "strong-accent": "marcato",
    "staccato": "staccato",
    "accent": "accent",
    "tenuto": "tenuto",
    "staccatissimo": "staccatissimo",
    "spiccato": "spiccato",
    "detached-legato": "detached-legato",
}
_SIMPLE_TYPES: tuple[tuple[Fraction, str], ...] = (
    (Fraction(8), "breve"),
    (Fraction(4), "whole"),
    (Fraction(2), "half"),
    (Fraction(1), "quarter"),
    (Fraction(1, 2), "eighth"),
    (Fraction(1, 4), "16th"),
    (Fraction(1, 8), "32nd"),
    (Fraction(1, 16), "64th"),
    (Fraction(1, 32), "128th"),
)
_KEY_FIFTHS = {
    0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: 6,
    5: -1, 10: -2, 3: -3, 8: -4, 1: -5,
}


def _fifths_for(key: KeySignature) -> int:
    relative_major = key.tonic if key.mode == "major" else (key.tonic + 3) % 12
    return _KEY_FIFTHS[relative_major]


def _key_from_fifths(fifths: int, mode: str) -> KeySignature:
    major_tonic = (fifths * 7) % 12
    if mode == "minor":
        return KeySignature(tonic=(major_tonic - 3) % 12, mode="minor")
    return KeySignature(tonic=major_tonic, mode="major")


def _pc_step_alter(pc: int, *, prefer_flats: bool) -> tuple[str, int]:
    pc = pc % 12
    table = _PC_STEP_FLAT if prefer_flats else _PC_STEP_SHARP
    return table[pc]


def _root_pc(step: str, alter: int) -> int:
    return (_STEP_PC[step] + alter) % 12


def _kebab(tag: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", lambda match: "-" + match.group(1), tag).lower()


def _child_text(element: ET.Element | None, tag: str, default: str | None = None) -> str | None:
    if element is None:
        return default
    found = element.find(tag)
    if found is None or found.text is None:
        return default
    return found.text.strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    for child in list(element):
        if _local(child.tag) == name:
            return child
    return None


def _frac(text: str, label: str = "value") -> Fraction:
    try:
        value = Fraction(text.strip())
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"Invalid rational {label}: {text!r}") from error
    return value


def _tick_exact(value: Fraction, divisions: int, label: str = "position") -> int:
    scaled = value * divisions
    if scaled.denominator != 1:
        raise ValueError(
            f"MusicXML {label} {value} is not representable at divisions={divisions}"
        )
    return int(scaled.numerator)


def _type_for(duration: Fraction) -> tuple[str, int] | None:
    for base, name in _SIMPLE_TYPES:
        if duration == base:
            return name, 0
        if duration == base * Fraction(3, 2):
            return name, 1
        if duration == base * Fraction(7, 4):
            return name, 2
    return None


def _sanitize_id(base: str, used: set[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", base)
    if not cleaned or not re.match(r"^[A-Za-z0-9_]", cleaned):
        cleaned = f"v-{cleaned}"
    return _fresh_id(cleaned, used)
